# Changelog

All notable changes to `data-quality-toolkit` are recorded here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and
the project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Per `docs/HONESTY-GATE.md`, a version number is a claim like any other, so
`0.1.0` is claimed only now that `docs/PLAN-TDD.md`'s cut line — its units 1-9 —
has actually been met.

Dates are the merge dates on `main`.

## [Unreleased]

## [1.18.0] — 2026-12-30

### Added

- **Automation: the change gate and `dqt schedule`.** A scheduled DQT has
  two failure modes and DQT now answers both halves. The change gate
  (`only_if_changed` + `change_probe_column`, per member config, also
  `--only-if-changed` / `--change-probe-column` on `dqt profile`) compares
  `MAX(column)` per table against the previous run's recorded probes
  (`run_table_probes`, schema version 5) and skips the full profile when
  nothing moved — so a 15-minute cron poll of an idle database costs one
  probe per table, not a scan. The first run always profiles (unknown is
  not "unchanged"), a scope change always re-runs, and every poll still
  records a run row so `/health/ready` keeps seeing a living loop.
  `dqt schedule --interval N` is the native loop for a supervised service
  manager: it never dies on a bad iteration, and `--once` is what cron
  calls. `docs/SCHEDULING.md` carries the cron / Task Scheduler / systemd
  recipes and the honest limits of the gate.
- **Coded sentinels on `NOT NULL` (`params.sentinels`).** A NULL is the
  obvious missing value; production tables also carry coded ones — `""`,
  `"N/A"`, `"نامشخص"`, `-99`. A `NOT NULL` rule may name up to 64 uniform
  scalar sentinels (all strings, or all finite numbers; booleans, `None`,
  NaN, infinity, empty and mixed lists are refused loudly by name) and
  count them as violations through ONE shared parameterized predicate —
  the grouped count, the bounded `sample_rows` evidence and the
  quarantine move are the same rows by construction. The values are bound
  parameters, never SQL text: an injection-string sentinel counts its row
  and breaks nothing. Without the key the compiled SQL is byte-identical
  to before. Parity task DQT-02; held by
  `tests/unit/sql/test_not_null_sentinels.py`.
- **String-hygiene rules and a third threshold tier.** Two new
  column-level expressions join the closed set (fourteen → sixteen):
  `STRING_LENGTH` counts non-NULL values whose character length falls
  outside `params.min`/`params.max` — the length comes from the dialect
  (`char_length_sql`), so T-SQL's space-stripping `LEN` is compensated
  (`LEN(col + N'x') - 1`) and trailing spaces count honestly on every
  engine, with Persian text counted in characters, not bytes.
  `WHITESPACE` counts values failing one closed `params.mode`:
  `leading_or_trailing`, `blank_only` or `internal_double`. Both are
  grouped single-pass counts with row filters, threshold ladders, bounded
  samples and quarantine moves — the counted, sampled and moved sets are
  the same rows by construction, through predicates shared with the
  engine (`dqt.sql._string_hygiene`). `RuleThresholds` gains its third
  rung (`critical_at` / `critical_percent_at`, reporting at `critical`
  severity, monotonicity enforced wherever the kinds agree); two-tier
  ladders are untouched and their messages byte-identical. Parity task
  DQT-03; held by `tests/unit/sql/test_string_hygiene_rules.py`,
  `tests/unit/sql/dialects/test_char_length_sql.py` and the extended
  `test_threshold_rules.py`.
- **Aggregate bounds, monotonicity, and four new semantic validators.**
  The closed set grows from sixteen to eighteen: `AGGREGATE_RANGE`
  asserts a column's aggregate (`params.func` from AVG/SUM/MIN/MAX) lies
  within `params.min`/`params.max` — one statement, one scan, and an empty
  or all-NULL column is a **named finding**, never a silent pass (the
  NEW-P lesson). `MONOTONIC` asserts the column ascends or descends
  relative to `params.order_by` under a closed `params.direction`, through
  one `LAG` window over a derived table; NULLs skip cleanly, ties violate
  only under the strict directions, and quarantine refuses it by name —
  moving rows moves the order. `order_by` is checked against the
  discovered columns, so an injection string is a named configuration
  error, not SQL. The classification facet gains four shape validators —
  `uuid` (RFC 4122 canonical form), `ipv4_address` (dotted-decimal, no
  leading zeros, ASCII digits only), `url` (the pragmatic http/https/ftp
  shape — a shape check, not reachability) and `iso_currency` (three
  uppercase letters; the register is deliberately not embedded, and the
  boundary is pinned by a test). Off-by-default privacy contract
  unchanged. Parity task DQT-04; held by
  `tests/unit/sql/test_aggregate_range_monotonic.py` and the extended
  `tests/unit/test_classification.py`.
- **COLUMN_ORDER: intra-row column comparisons.** The closed set grows
  from eighteen to nineteen: a table-scoped count rule asserting
  `left_column <op> right_column` (e.g. `start_date <= end_date`,
  `discount <= price`) over one grouped scan. The operator is a closed
  map (`<`, `<=`, `>`, `>=`, `==`, `!=` — the SQL operator is the map's
  value, never the raw text); both columns are checked against the
  discovered table and must differ, so an injection string is a named
  configuration error. Rows with NULL on either side are not violations
  (a missing end date is a completeness problem, not an ordering one).
  The predicate is shared with the quarantine move through
  `dqt.sql._column_order`, so the counted and moved sets are the same
  rows by construction. The expression is filterable (the derived table
  carries the population), sampleable, and threshold-laddered — its
  aggregate projects `COUNT(*)`, so percent bounds have a real
  denominator, unlike `CONDITIONAL_NOT_NULL`'s. Parity task DQT-05;
  held by `tests/unit/sql/test_column_order.py`.
- **TEMPORAL_WINDOW and PARENT_COVERAGE: the cross-table pair.** The
  closed set grows from nineteen to twenty-one. `TEMPORAL_WINDOW`
  asserts a child table's `event_column` falls within the parent's
  `[start_column, end_column]` (either bound optional; a NULL upper bound
  is an OPEN interval — the living person whose `death_date IS NULL` must
  not have every event violate the rule), through one INNER JOIN: orphans
  are excluded because `FOREIGN_KEY` owns them. `PARENT_COVERAGE` asserts
  every row of the target (parent) table has at least `min_children`
  (default 1, bound as a parameter) matching rows in `child_table`,
  through one correlated aggregate — no rows materialised. Both validate
  every table and column name against the discovered schema (an injection
  string is a named configuration error; the tables survive the attempt),
  quote through the live dialect, match composite keys whole, answer on
  empty tables (the NEW-P lesson), and ladder thresholds with a real
  denominator. Parity task DQT-06; held by
  `tests/unit/sql/test_cross_table_rules.py`.
- **SCHEMA_SPEC: the zero-query spec comparison, and the ODCS v3
  contract converter.** The closed set grows from twenty-one to
  twenty-two: `SCHEMA_SPEC` compares the discovered columns against
  `params.expected_columns` (`{col: {"type"?: str, "nullable"?: bool}}`
  plus `allow_extra_columns`) with **zero SQL queries** — the verdict is
  computed from the discovery pass the run already paid for, the shape
  `SCHEMA_MATCH` established; unknown keys inside a spec entry are
  refused by name (a typo'd key is never silently ignored). The new
  `dqt.contracts` module converts between the Open Data Contract Standard
  (v3) and `list[RuleConfig]` — stdlib plus the existing YAML loader only
  — for the seven checks DQT's expressions can carry (`not_null`,
  `unique`, `range`, `regex`, `freshness`, `row_count`, `schema_spec`);
  an unsupported ODCS check (a custom-SQL check, most dangerously) and an
  unexpressible DQT rule (coded sentinels, `MONOTONIC`, …) are both
  refused loudly by name rather than silently dropped (the NEW-Q rule, in
  both directions). A rule that survives `export -> import` comes back
  equal. Parity task DQT-07; held by
  `tests/unit/sql/test_schema_spec_rule.py` (a CountingConnection proves
  zero queries) and `tests/unit/test_odcs_contracts.py`.
- **Segmented checks: `RuleConfig.group_by`.** A count-based rule can now
  be evaluated **per group** — per `branch_id`, or per `(country, status)`
  — in one set-based `GROUP BY` pass. The finding reports the total number
  of failing groups and names the worst `MAX_GROUP_EVIDENCE` (10) groups in
  `evidence["failing_groups"]`, each with its group values, row count and
  violation count. The cost is constant in group cardinality — a one-row
  summary statement and a bounded top-10 fetch through the dialect's
  `limited_select_sql`, both built from the one grouped subquery; the group
  set is never materialised on the client, and a `CountingConnection` test
  proves the query count does not grow with the group set. Group columns
  are bounded (at most four, non-empty strings — frozen with a dated
  comment) and checked against the discovered table, so an injection string
  is a named error and the table survives the attempt. Groupable: NOT
  NULL, UNIQUE, RANGE, REGEX, CONDITIONAL_NOT_NULL, COLUMN_ORDER,
  ROW_COUNT, STRING_LENGTH, WHITESPACE. `FRESHNESS` is excluded on purpose
  — its verdict compares each group's newest timestamp against now in
  Python, so an exact grouped total would need every group's newest value
  on the client (the unbounded set this forbids) or engine-specific date
  arithmetic; it is refused by name, as are `sample_rows` (carried with
  `group_by`) and every non-count expression. Parity task DQT-08; held by
  `tests/unit/sql/test_group_by_rules.py`.
- **Cross-connection reconciliation, and grouped/filtered matching
  (`ROW_COUNT_MATCH` / `AGGREGATE_MATCH`).** The reconciliation pair gains
  three things (parity DQT-09). `params.source_filter` /
  `params.reference_filter` narrow each side through the closed `RuleFilter`
  operator set — zero raw SQL. `group_by` segments the reconciliation per
  group, reporting the total mismatching groups and the worst ten in
  `evidence["mismatched_groups"]`. And `params.reference_connection` names a
  secondary connection (`DQPipelineConfig.reference_connections`, each
  enforced read-only at config load — DQT opens it itself), so two databases
  on two engines can be reconciled: each side is one read-only aggregate
  query, compared in Python on `Decimal` — never float drift on financial
  sums — with the group cardinality capped at 10 000 distinct groups (a side
  exceeding it is refused loudly, never materialised). The plain scalar
  same-connection case keeps the proven CROSS JOIN. Parity task DQT-09; held
  by `tests/unit/sql/test_cross_connection_reconciliation.py`.
- **`KEY_DIFF`: key-based table comparison.** A twenty-third expression
  joins the closed set: `KEY_DIFF` compares a target table against a
  same-connection reference table on `params.key_columns` (and optional
  `params.compare_columns`), counting three disjoint categories in at most
  two set-based queries — keys missing in target, extra in target, and
  value mismatches, the last via a NULL-safe inequality portable across
  SQLite, PostgreSQL and SQL Server (never `IS DISTINCT FROM`, which SQL
  Server before 2022 lacks). Duplicate keys on either side are detected and
  reported as a loud finding rather than silently multiplying rows in the
  join; `thresholds` tier the total discrepancy count, and `sample_rows`
  adds one bounded `LIMIT 5` sample query. Parity task DQT-10; held by
  `tests/unit/sql/test_key_diff_rule.py`.
- **Rich profiling: type-gated counters and opt-in format-pattern mining.**
  The profiler moves from the basic five statistics toward fg-data-profiling /
  DataCleaner depth WITHOUT breaking the single-pass-per-table invariant
  (parity DQT-11): the same single aggregate SELECT now also computes,
  type-gated — numeric columns `zero_count`, `negative_count` and the
  dialect's `stddev` (PostgreSQL `STDDEV_SAMP`, SQL Server `STDEV`, sample;
  SQLite reports `None` rather than passing a population figure off as the
  same statistic), text columns `empty_string_count`, `min_length`,
  `max_length`. `ProfilingConfig.extract_patterns` (default off, frozen with
  a dated comment) enables bounded format-pattern mining: each text column's
  sampled values become fixed-width character-class masks, the most common
  five riding on `ColumnResult.patterns`. The masks tell Persian/Arabic-Indic
  digits (`۹`) from ASCII digits (`9`) and Persian/Arabic letters (`ف`)
  from ASCII letters (`A`), so a column mixing the encodings — a bug common
  in Iranian databases — shows as two masks, a visual finding. Mining is off
  by default because it samples (adds statements); the single-pass profile
  stays one query per table. Parity task DQT-11; held by
  `tests/unit/sql/test_rich_profiling.py`.
- **Candidate key discovery in SQL, and run-to-run diff.** Parity task
  DQT-12, two halves. *Discovery*: `ProfilingConfig.discover_dependencies`
  (default off, frozen with a dated comment) turns on clean-room set-based
  discovery in the new `dqt.sql.dependencies` — single-column and two-column
  unique column combinations (`COUNT(*)` equals the distinct-combination
  count) and `X -> Y` functional dependencies measured by the g1 violation
  ratio (the distinct `(X, Y)` pairs beyond the one each `X` is allowed;
  zero means the dependency holds). Bounded by `max_fd_columns` (default
  15): the discovery functions refuse a wider table by name, and the
  profiler skips it rather than failing the whole profile, because the pair
  scan is quadratic. `dqt suggest-rules --discover-dependencies` (and
  `suggest_rules(discover_dependencies=True)`) adds a `UNIQUE_TOGETHER`
  candidate for every discovered composite key — the one suggestion the
  per-column derive cannot make, because it sees one column at a time.
  NULLs are not special-cased in v1; the module docstring states the
  caveat. *Comparison*: `compare_runs(store, base_run_id, target_run_id)`
  diffs two stored runs — schema additions/removals, row-count deltas,
  per-column score/null/distinct/min/max deltas (a declined distinct count
  is absent, never zero), and newly appeared versus resolved issues keyed
  by `(rule, schema, table, column, dimension)` rather than the per-run id
  — read from the store, never the live database, and refusing an unstored
  run by name. Rendered as a bilingual EN/FA HTML diff or printed as a text
  summary by `dqt diff-runs --base ... --target ...`; an inspection command,
  not a gate (exit 3 only when a run is not stored). Held by
  `tests/unit/sql/test_dependency_discovery.py` and
  `tests/unit/sql/test_run_comparison.py`.
- **Durable run-store migrations, and alert suppression/grouping.** Parity
  task DQT-13, two halves that only work together. *Migrations*:
  `RunStore.init_schema` no longer refuses the store's own past — a v3-or-
  newer store migrates forward through the ordered, purely additive chain
  (`_MIGRATION_DDL`: v3→v4 `run_excluded_tables`, v4→v5
  `run_table_probes`, v5→v6 `alert_state`), one transaction, every historical
  row intact (runs, metrics, issues, rule results, the cleansing plan/log
  `revert` reads). A store *newer* than the running DQT, one below the v3
  baseline, or one that is not a readable database is refused loudly as the
  new `StorageError` — naming the file, the version found, and the fix — and
  refusals write nothing. The version history is git-verified: the chain is
  additive, no column was ever altered, so the frozen migration DDL cannot
  drift from what each version actually ran. *Suppression*:
  `ActionConfig.cooldown_seconds` (default 0, bounded 0…604800) and
  `group_by_dimension` (default False), both frozen with a dated comment so
  pre-DQT-13 configs parse unchanged. The window is durable `alert_state`
  state — a scheduled job is a fresh process each run — keyed by
  `(action, connection[, dimension])`; `group_by_dimension` fires one alert
  per DQ dimension the run's issues carry, each with its own cooldown and a
  payload scoped to it. A failed delivery is never recorded (retried, not
  suppressed by an alert that never arrived); any failure to read the state
  reads as "never sent", because a missed notification is worse than a
  duplicate. `dqt profile` wires the store through; `dqt check` persists no
  runs and so never suppresses — a CI gate has no yesterday. Suppressed
  deliveries are reported on stderr explicitly. Held by
  `tests/unit/common/test_storage_migration.py` and
  `tests/unit/test_alerts.py` (the contract test runs a live localhost
  server through a 300-second cooldown with an injected clock).
- **A statistical anomaly engine over stored metric history.** Parity task
  DQT-14, the `G5 = 9` half against Deequ's `MetricsRepository` and
  Elementary's training-window detection, on 100% stdlib `statistics` (no
  scipy). The new `dqt.sql.anomaly` module holds pure judges -- no store, no
  clock, no I/O -- so every number is hand-testable: `z_score` (mean ± k ×
  sample stdev), `mad` (median ± k × 1.4826 × MAD, the robust sibling: one
  corrupted historical observation widens a z band and can let a genuine fall
  slip under it, while the median barely moves and the MAD stays near zero, so
  MAD still flags it), `ewma` (exponentially weighted moving average center),
  `relative_rate` (change relative to the previous run, `eps`-guarded against
  a zero previous value), and `weekday_seasonal` (a band over the runs of the
  current run's weekday -- a weekend dip is normal, the same dip on a Tuesday
  is not). The zero-spread guard replaces the band with `tolerance` when the
  history is flat: any move past it flags, a zero move passes, and a
  `ZeroDivisionError` is structurally impossible. Direction control:
  `fall_only` (default, for scores in `[0, 1]` so cleaner data never alerts),
  `rise_only`, `both` (essential for row-count volume, where a 10x duplicate
  load is a rise). `AnomalyConfig` + `DQPipelineConfig.anomaly` (None by
  default, frozen with a dated comment); `monitoring.anomaly_issues` is the
  store-wired layer -- column-scoped dimension metrics become warning issues
  in their dimension, `row_count` anomalies are detected but ride on the
  metric's metadata (the closed six-dimension set has no honest name for a
  volume spike, and `DQIssue.dimension` is DB-enforced). **The honesty rule is
  load-bearing:** fewer than `min_history_runs` observations is insufficient
  history -- zero issues, and the count recorded as
  `anomaly_insufficient_history_count`, never a verdict invented from two data
  points; `weekday_seasonal` applies the same rule per weekday. The trends
  chart now draws each series' own mean ± stdev as a descriptive band (the
  HTML screens are not a frozen surface). Held by
  `tests/unit/sql/test_anomaly_detection.py` (39 tests, every number
  hand-computed and re-derived in a scratch calculation) plus viz/trends tests.
- **Ecosystem and agentic surfaces: the veridist bridge, CLI bridge flags,
  and a read-only MCP server.** Parity task DQT-15, closing `G6`/`G9`/`G10`.
  Three pieces. *The bridge*: a new `dqt/bridges/veridist.py` -- the only
  module allowed to know `veridist` exists, importing it lazily so `import
  dqt` works without it -- fits a probability distribution to a sampled
  numeric column (`sample_numeric_column` -> `run_veridist` ->
  `attach_veridist_result`, plus a `VeridistBridge`). An optional
  `status_column` marks right-censoring (an *event observed* flag: truthy is
  exact, falsy is censored at the value; a NULL value is skipped, never
  censored). The family picks the observation class (lifetime families take
  `ExactLifetime`/`RightCensoredLifetime`, value families
  `ExactValue`/`RightCensoredValue`), and `veridist.fit(family,
  observations)` is called positionally, matching veridist 2.5.0's
  positional-only signature -- verified against its source, since the sibling
  is not a DQT dependency. A `FitFailure` is recorded as a note, never
  raised. *The report*: `_external_section` now branches on payload shape --
  a veridist fit renders under "Distribution fit" (family, parameters,
  event/censoring counts, convergence), the missingness table under "Missing
  Data" as before -- bilingual EN/FA, escaped, degrading gracefully on a
  malformed payload. *The CLI*: `dqt profile --bridge-missingly` and
  `--bridge-veridist TABLE.COLUMN` fold a sibling's findings into the run and
  re-render the report; a missing sibling, a bad spec, or a failure is
  reported on stderr and skipped, never touching the run's exit code.
  `tools/arch_audit.py` extends the sibling rule to veridist (an import
  outside `bridges/` is a build failure), and the `bridges` extra gains
  `veridist>=2.5`. *The MCP server*: `dqt/mcp_server.py`, surfaced as
  `dqt mcp --store PATH`, is a stdlib-only Model Context Protocol server
  speaking JSON-RPC 2.0 over stdio with five read-only tools (`list_runs`,
  `get_run_summary`, `list_issues`, `get_fleet_health`,
  `suggest_rules_from_store`). **Read-only is structural, not a promise**:
  the module imports only json, the version, `RunStore` and the rule
  suggester, none of which can reach cleansing -- proven by a direct AST
  check and a subprocess that imports the server and asserts
  `dqt.sql.cleansing` never enters `sys.modules`. Unknown tools, missing
  runs, and unreadable stores come back as structured JSON-RPC errors, never
  crashes. `dqt.mcp_server` joins the pinned public surface. Held by
  `tests/unit/bridges/test_veridist_bridge.py`,
  `tests/unit/test_cli_bridges.py`, `tests/unit/test_mcp_server.py`, and the
  report-panel and arch-audit additions.

## [1.17.0] — 2026-12-28

### Added

- **Exclusion visibility, end to end.** A table dropped by the include/exclude
  filters used to vanish without a trace: a DBA could not tell "never
  profiled" from "deliberately skipped". The pipeline now records every
  dropped table and why (`ExcludedTable`, surfaced as
  `PipelineResult.excluded_tables`), the HTML report gains an
  excluded-tables section, the run store persists them in a new
  `run_excluded_tables` table, and the run explorer lists them with their
  reasons. **Operational note:** the store schema moves from version 3 to 4.
  Per the store's design it is a local artifact meant to be recreated, so a
  pre-existing store file is rebuilt on next use — move or delete old store
  files before upgrading, and expect historical runs to be gone.
- **Fleet view (`/ui/fleet`).** One row per connection — run count, failed
  count, and the newest run's status with a link through to it — so a DBA
  watching many databases sees which ones are healthy without opening each
  one. Backed by `load_fleet_summary`, a single aggregating query (window
  pick plus group count), so the screen costs one round-trip and grows with
  connections, never with runs. The overview nav links to it.
- **Score trends (`/ui/trends`).** The newest successful run's column-level
  completeness metrics, traced back through the store and drawn one trend
  chart each (`get_metric_score_trend`), so a DBA sees how quality has been
  moving rather than only where it stands today. A store with no successful
  run, or a run with no column metrics, renders the trends empty state.
- **Optional token auth for the web UI.** Setting `DQT_UI_TOKEN` turns on a
  token gate (`UITokenAuthMiddleware`) for every route but the liveness
  probe — the answer to exposing the dashboard beyond loopback. The token
  arrives as an `Authorization: Bearer` header (or, for a plain browser, a
  `token` query parameter) and is compared with `hmac.compare_digest`; it is
  never hardcoded and never logged. Unset, the previous behaviour is
  unchanged.
- **Glob patterns in table filters.** `include_tables` / `exclude_tables`
  accept glob patterns (`tmp_*`, `[seq]`, `?`) via `fnmatchcase` in addition
  to exact names, so bulk exclusions no longer need one entry per table.
  Exact names keep matching exactly; include is still applied before
  exclude.
- **`metric_thresholds` implemented.** The config field was loaded and
  validated but never consumed: its docstring promised that scores below
  the threshold raise issues, and nothing did. `threshold_issues` (a sibling
  of `drift_issues` in `dqt.sql.monitoring`) now judges each run-level
  dimension rollup against its floor and raises an error-severity issue per
  breach — a declared floor is a gate failure, not the statistical wobble
  drift reports. Those issues flow into the existing `dqt.alerts` dispatch,
  closing the score-threshold alerting loop: a breached floor becomes an
  issue that reaches a configured webhook.
- **A JSON health endpoint for external monitors (`/health/ready`).** A
  scheduled DQT has two failure modes: the run happens and finds bad data
  (the alerts' job), and the run never happens at all (nothing's job — the
  cron entry dies, the machine reboots, the store fills). This endpoint
  answers the second: a compact JSON report — an envelope of `status`
  (`Healthy`/`Degraded`/`Unhealthy`, the worst of the checks),
  `totalDuration` and `entries`, with `HH:MM:SS.fffffff` durations on a
  monotonic clock — published with HTTP 200 for Healthy/Degraded and 503
  for Unhealthy, JSON on both, because the monitor parses the body on
  failure too. Three checks, each a real operation rather than metadata:
  the run store answers a read-only query; the newest run is inside
  `DQT_HEALTH_MAX_AGE_HOURS` (default 26 — a daily pipeline with two hours
  of slack); and, when `DQT_HEALTH_MIN_SCORE` is set, the newest run's mean
  dimension score holds the floor (below it is Degraded, not Unhealthy —
  the service works, and the red channel for quality stays the alerts). A
  broken environment value is published as an Unhealthy `configuration`
  entry, never a crash: an endpoint answering 500 with a traceback is the
  one failure mode it must not have. The route follows `DQT_UI_TOKEN` like
  the rest of the app; the monitoring owner configures the agent's
  credentials separately.
- **A self-refreshing wallboard (`/ui/wall`).** The fleet table is the
  detail view; the wall is the screen-on-a-wall view — one tile per
  connection, red when its newest run failed or is too old to trust (a
  pipeline that stopped running is an outage even when its last word was
  "success"), yellow when the newest run was partial, green otherwise.
  Attention-getting tiles sort first, oldest within a state, and the page
  refreshes itself every 60 seconds. The staleness window is the same
  `DQT_HEALTH_MAX_AGE_HOURS` knob; the overview nav links to it.
- **Dimension sparklines on the overview + a score column on the fleet.**
  The dimension cards answer which way quality is going, not only how it
  stands: run-scope rollups for the newest runs are read in one round-trip
  and drawn card-sized by `viz.sparkline` — `trend_line`'s honesty included
  (one point is a text answer, not a dot). The fleet table gains the newest
  run's rollup mean as a scannable, sortable number (`n/a` without rollups —
  None is not 0). Also fixes a latent visual defect found on the way: the
  trend chart's line had no CSS rule and every trend ever drawn was
  invisible — structure was tested, visibility never was.
- **The dashboard got interactive — and the no-JS rule became "JS not
  required" (`docs/PLAN-VIZ-UI.md` §2.4, dated revision; the SPA rejection
  stands).** One hand-written inline script — no dependencies, no build
  step — enhances pages that were already complete without it: click-to-sort
  on every table (numeric-aware, direction announced through `aria-sort`),
  instant search on the lists that grow without bound (issues, columns,
  fleet — the input is server-rendered and hidden until the script ran), a
  dark mode that is a theme rather than a second stylesheet (one palette of
  CSS variables defined twice; the dark palette clears the same WCAG AA
  contrast tests as the light one, measured not eyeballed; resolved
  pre-paint from `?theme=`, then localStorage, then the OS preference),
  collapsible sections via native `<details>` with the count riding the
  summary, and self-refreshing overview/fleet (body swap through
  `DOMParser`, scroll preserved, wiring re-run idempotently). Language
  became reachable at last: `?lang=fa` drives every screen — Persian was
  implemented across the glossary and the pages, but no route carried it —
  with a frame-level switch that keeps the path and every other query
  parameter. Timestamps render as `<time>` elements: absolute ISO with
  scripting off, relative words and local time in the title with it. Tables
  shrink rather than restructure on phones. The old "no JavaScript" test
  became "JavaScript is not required": the two trusted scripts are stripped
  and asserted known, and any other script or inline handler still fails
  the suite.
- **Global search, table dossier, grouped issues, run comparison — the
  DBA's questions, answered in pages.** `/ui/search?q=` finds tables
  (union of metric and issue references), rules and runs by name, with
  LIKE metacharacters escaped so a query is a substring, not SQL;
  `/ui/tables/{name}` is the dossier — the runs that profiled a table,
  the newest run's column statistics for it, and that run's issues, with
  an unknown table answered honestly instead of 404'd. The issues list
  gains a grouped lens (`/issues/grouped`): one row per problem shape
  with counts and a sample message, folded in the database by GROUP BY,
  worst severity first — the dozen, not the four thousand.
  `/ui/compare?a=&b=` puts two runs side by side: dimension deltas
  coloured by direction (biggest movers first; a dimension one run never
  measured is n/a, never an invented zero) and the new/resolved/changed
  issue-group diffs, keyed by problem shape because issue ids carry their
  run. Every screen carries the search form; the run explorer's table
  names link to their dossiers. A source-parsing test now fails on any
  glossary key defined twice — a duplicated key is silently overwritten
  by Python's dict semantics, and a test comparing `translate()` with
  `translate()` cannot see it.
- **Multi-database: `dqt fleet`, a store that survives concurrent
  writers, and a per-database view in the UI.** A fleet file lists member
  config files — the very files single runs load, so a member cannot drift
  from what one run accepts — and `dqt fleet` runs them concurrently in a
  bounded thread pool against one shared store: the drivers release the GIL
  while queries are in flight, and the store now asks thirty seconds of
  busy handler instead of SQLite's five, so a queued writer waits instead
  of dying (a six-second lock reproduced "database is locked" in a failing
  test before the fix). A member that cannot run becomes an outcome, not
  an exception; the exit code is the worst across members on the DQT-06
  contract, so CI can gate a whole fleet with one command. Two races the
  tests found and fixed: member paths resolve beside the fleet file, and
  the store schema is created once before the fan-out (concurrent
  `init_schema` on a brand-new store raced on its user_version guard). The
  UI gains the per-database view: `?connection=` filters the overview to
  one connection's runs, and the fleet table's connection names — and the
  wall's tiles — link to it.

### Changed

- **Deduplicate at scale: streamed log, one set-based delete.** The
  benchmark that prompted it: profiling 2,000,000 rows takes 7.7 seconds,
  because every stage is set-based SQL inside the engine and nothing
  travels to Python. Deduplicate was the exception — it materialised the
  whole ranked duplicate set and deleted row by row. Now the doomed rows
  stream through the dialect's streaming cursor in pages of a thousand (a
  named server-side cursor on PostgreSQL, lazy cursors elsewhere), and the
  delete is one statement per dialect: row-value `IN` over the unique
  identity on SQLite and PostgreSQL, an `EXISTS` join on SQL Server.
  Tie-safe by construction: the ranking orders by the row identity, which
  is unique, so the streamed log and the deleted set agree exactly. The
  same benchmark answers the polars question — pulling millions of rows
  into a client DataFrame is strictly slower and hungrier than
  engine-side aggregation, so the scale path stays SQL-first. Opt-in
  scale test: `DQT_SCALE_TEST=1`.

### Docs

- **README and GETTING-STARTED brought up to date with the 1.15.0/1.16.0
  releases** — the delivery workflow lists them as affected documentation,
  and the 1.16.0 cut missed them. GETTING-STARTED's `--language fa` example
  still said "Persian headings" (the pre-1.15.0 PDF-only behaviour); it now
  shows the flag driving both artifacts, and the suggest-rules section
  documents `--from-store` (measurements, not values — no REFERENCE in
  store mode) and YAML output. The README's candidate-rules bullet and CLI
  examples gain store mode and the JSON/YAML choice; the Reporting bullet
  names the bilingual report.
- **`docs/CONVENTIONS-DQT.md` facet and platform tables re-verified against
  the tree, 2026-12-21** (`main` at `53193bb`); the "Statuses verified" stamp
  moves with the re-check, per the rule `test_docs_match_the_code.py` states.
  Four stale claims corrected: the Rules row was missing `DATE_GAP` (1.13.0);
  the CLI row was missing `dqt suggest-rules` (1.10.0, extended 1.16.0); the
  Viz/UI row quoted `PLAN-VIZ-UI.md`'s pre-reversal Jinja2 state — the plan
  reversed that decision on 2026-09-05 (the facet must work with no extras),
  and the code shares rendering through the dependency-free `dqt._html`
  builders; the Reports row's held-by list predated the bilingual report
  tests. The platform table's "Status in 1.14.1" header now says 1.16.0.
  Every named test file and module in the tables was confirmed to exist.
- **`docs/00-START-HERE.md` §3 re-verified against the tree, 2026-12-21**
  (`main` at `423c487`): every gate re-run green, every test file named in
  §3.1 confirmed to exist, the fourteen-expression closed set, the storage
  tables and the six dimensions re-counted against the code. Four test paths
  were wrong or directory-ambiguous and are corrected to their real
  locations — `test_rule_thresholds_models.py`, `test_config_loader.py` and
  `test_models.py` live under `tests/unit/common/`, and
  `test_cleansing_roundtrip.py` is an integration test that was listed among
  unit files. §3.2's gaps and §3.3's non-problems re-checked and still
  accurate; the section is re-stamped with the date, commit and what was
  checked. The section's own rule caught the drift it exists to catch.
- **The two deferred 1.6 UX items (Talend column quality bar, fg Alerts
  block) were analyzed before building, and recorded as two owner design
  questions rather than code.** The empty-vs-complete bar half already
  exists (`_score_badge` → `viz.scorecard`); the three-way
  valid/invalid/empty bar cannot be honest on DQT's per-expression verdict
  model (overlapping categories), per-column "checked" is not derivable
  from issues, and the fg Alerts role is already played by the report's
  Issues table — its delta is statistical detectors plus dispatch-time
  plumbing. Full analysis: `docs/dqt_competitors.md` §2.5 update and the
  parity roadmap in `engineering-docs`.

## [1.16.0] — 2026-12-21

### Added

- **`dqt suggest-rules` follow-ups (parity 1.4) — YAML output and
  store-based suggestion.**
  - `render_rules(rules, fmt)` writes the review file as JSON (the original
    payload, byte-identical) or YAML — the format rule files in this
    ecosystem are written in, and the one a DBA reviews and edits. YAML
    preserves rule order (`sort_keys=False`) and writes non-ASCII values
    unescaped (`allow_unicode=True`): a Persian enum value is data, not an
    escape sequence, in the one file a DBA is meant to read. The CLI picks
    YAML when `--output` ends in `.yaml`/`.yml`; `--format` overrides.
  - `suggest_rules_from_store(store)` derives keep-rule candidates — NOT
    NULL for complete columns, UNIQUE for keys, RANGE for numeric bounds —
    from the most recent run's stored column statistics, through the same
    pure derivation the live path uses. The store holds measurements, not
    values, so **no REFERENCE suggestion is possible in store mode** —
    asserted against the live path on the same seed, which does propose it.
    `dqt suggest-rules --from-store [--store PATH]`; exactly one of
    `--dsn`/`--from-store` (else exit 3, NEW-V); `--schema` is live-only.
  - Held by `tests/unit/test_suggest_store_format.py` (18 tests, every
    expectation hand-derived from the seed — the first draft of the list
    missed `orders_id_range`, and the live path suggesting the same rule on
    the same data is recorded in the test comments as the consistency store
    mode exists to keep). diff-cover: 100% of the 57 changed lines; overall
    coverage 95.87%.

### Fixed

- **`tools/doc_audit.py` baseline keys are now platform-portable (BACKLOG
  NEW-L).** `Violation.key()` normalises the path to POSIX form before
  composing the key, so a baseline written on Windows is accepted on Linux
  and vice versa — measured: a planted-violation tree writes
  `src/pkg/mod.py::f::missing-docstring` (forward slashes) on Windows and
  the tool accepts it back. The fix landed in the engineering standard's
  copies first and was re-vendored here; all copies byte-identical. The tool
  is otherwise unchanged: doctests 17 passed, the zero-tolerance gate still
  exits 0.

### Docs

- **Q3 decided** (owner delegation): `DELETE` remains a cleansing primitive for
  `deduplicate` only — logged whole-row, guarded, revertible; **quarantine is
  the default path for rule-invalid rows**. The ban proposal rested on `DELETE`
  being irreversible, which it has not been since DQT-05/NEW-N. No code change;
  `CONVENTIONS-DQT.md` §1 S5 and `BACKLOG.md` §3 Q3 moved from proposal/open to
  decided. Full record:
  `engineering-docs/data-quality-toolkit/docs/decisions/001`.

## [1.15.0] — 2026-12-21

### Added

- **The HTML report speaks the report's language —
  `generate_html_report(result, output_path, language="en"|"fa")`.**
  `docs/CONVENTIONS-DQT.md` describes the Reports facet as bilingual EN/FA;
  that was true of the PDF (`generate_pdf_report(language=...)`) and not of
  the HTML report, which hardcoded every reader-facing string in English.
  The claim is kept true by fixing the code, not by weakening the document:
  a `fa` report is laid out right-to-left (`<html lang="fa" dir="rtl">`),
  takes every heading, label, status word, severity word, verdict word,
  chart title and scorecard phrase from the closed `dqt.i18n` glossary
  (41 new rows — including the test that no two keys share a Persian word),
  and wraps database identifiers in `ltr_span` so the bidirectional
  algorithm cannot reorder `orders.customer_id` — mirror the layout, not
  the data. `en` output is byte-identical to the previous artifact, pinned
  by tests (including explicit-en-equals-default). `DQTPipeline` gained
  `report_language=...`, and `dqt profile --language` now drives both
  artifacts. `viz.scorecard` learned the two fixed phrases it owns
  (`not measured`, `(approximate)`); the module stays pure — its only
  import is the glossary. Held by
  `tests/unit/sql/test_report_language.py` (20 tests: direction, Persian
  words, English byte-stability, ZWNJ-bearing Persian identifier fixtures
  per `AGENTS.md`, scorecard phrases, pipeline + CLI end-to-end, stage
  errors). diff-cover: 100% of the 35 changed lines; overall coverage
  95.80%.

### Fixed

- **The status badge was escaped markup rendered as literal text.**
  `_status_badge` returned a plain `str`, so `element()` escaped it and the
  CSS class never reached the page — a reader saw
  `<span class="badge err">failed</span>` as text. It now returns `Raw`
  like every other badge. The contract tests (`assert status in html`)
  stayed green throughout.
- **The chart contract test pinned the internal key** (`referential_integrity`)
  instead of the reader-facing word. It now asserts the glossary's English
  row — printing the internal identifier at a reader is exactly what the
  glossary exists to prevent, and the test was encoding the other side of
  that rule.

### Docs

- **NEW-R resolved** (docs-only): the `Rule` docstring claimed rules are
  "converted to `Rule` instances by the rules engine"; `apply_rules`
  consumes `RuleConfig` directly and no such conversion exists. The
  docstring now states what is true — `Rule` is the domain shape the data
  model describes, and the engine evaluates `RuleConfig` directly. Wiring
  a conversion was rejected: it would change `apply_rules`' frozen public
  surface for a field-for-field identical object. `docs/BACKLOG.md` NEW-R
  marked fixed with the decision recorded; the honest note in
  `docs/CONVENTIONS-DQT-data-model.md` updated in the same change.

## [1.14.1] — 2026-12-15

### Added

- **A permanent complete-feature acceptance suite (`tests/acceptance/`).**
  The 2026-12-15 comprehensive verification (58/58 checks: 39 CLI + 11 API +
  8 live-server) ported into the repo as pytest: one real `dqt profile` run
  against a hand-seeded eight-table world, every one of its 22 rule verdicts
  compared against a manifest whose expectations are derived by hand before
  any code runs (the derivations live in `demo_assets.py`), the three
  exit-code contracts, `suggest-rules`, the dashboard's HTTP endpoints, and
  the API facets end to end — RunStore idempotency + CHECK-violation
  rollback (NEW-Y), the semantic validator's three finding classes, a
  cleansing plan/apply/revert round-trip (deduplicate + quarantine), and
  two-run drift detection with a mutation between. CI runs it in the
  integration job (SQLite profile, no coverage gate — it proves behaviour,
  it adds no source lines). The live-server facet stays where it belongs:
  the integration suite's `TestDateGapOnSqlServer` /
  `TestDateGapOnPostgresql` and the regex-refusal test, on real engines in
  CI.

## [1.14.0] — 2026-12-15

### Added

- **SQL Server `regex` follows the server, not the version — a capability
  probe verifies `REGEXP_LIKE` before any rule uses it (BACKLOG NEW-O).**
  `regex_not_matching_predicate` now takes the run's DSN and probes: one
  harmless SELECT checks `REGEXP_LIKE` in the exact shape the native
  predicate emits — a matching pair must answer truthy, a non-matching
  pair falsy — so a swapped argument order or unexpected semantics fail
  loudly instead of silently answering a different question. A server that
  demonstrates the semantics gets `<col> IS NOT NULL AND NOT
  REGEXP_LIKE(<col>, ?)`, the same explicit NULL guard and bound
  placeholder the SQLite and PostgreSQL predicates carry; one without it
  (measured: the owner's SQL Server 2019 Enterprise — error 195 on all four
  `REGEXP_*` names, 2026-12-15 — and the CI's 2022 container) keeps the
  named refusal, byte-identical. Answers are cached per DSN per process;
  connectivity failure and unexpected semantics are never cached. The
  protocol gains an optional `connection_config` on
  `regex_not_matching_predicate` — the always-native dialects ignore it,
  and every two-argument caller keeps working unchanged. Owner directive
  honored: «نباید محدود به ورژن سرور باشی» — version-agnostic by
  construction.

## [1.13.0] — 2026-12-15

### Added

- **`DATE_GAP` — coverage continuity as a rule expression (parity 1.3b).**
  A table-level rule that walks the span between a date column's MIN and
  MAX and reports the **business days missing** from it — not calendar
  gaps, so a table that lands only on business days does not report weekend
  noise. `params.exclude_weekends` (bool) and `params.exclude_dates` (a
  bounded list of strict ISO-8601 days, ASCII digits — a Persian-digit date
  is refused by name, not misread) remove days from the count. The day
  *set* is fetched by one bounded statement — a new dialect capability,
  `bounded_distinct_select_sql` (`SELECT DISTINCT TOP (n)` in T-SQL;
  `DISTINCT ... LIMIT n` elsewhere) — because the exclusion algebra must
  know which excluded days also carry rows; the walk is capped at 36,600
  days and refuses by name beyond it. The type gate is per dialect
  (`supports_date_gap`): PostgreSQL and SQL Server walk true `date` columns
  only — timestamps are refused by name, not truncated; SQLite walks
  orderable types under the repo's ISO-text convention, and a
  timestamp-shaped literal's day is its calendar day as stored. An empty
  table or all-NULL column is a finding, not a crash; percent thresholds
  have their denominator (the business days in the span). TDD: the engine
  tests were red first (22 of 23 failing pre-implementation, the settled
  semantics hand-derived in the test module docstring); the live engines
  prove the walk and the strict gate in CI.

## [1.12.2] — 2026-12-15

### Changed

- **`DQIssue.dimension` is typed as the closed `DQDimension` set** instead of
  a free-form `str` — the type-level guard closing the last layer of the
  documented gap (METRICS-FA §8 item 1). Runtime behaviour is deliberately
  unchanged: a dataclass annotation is not enforced at construction, and an
  out-of-set dimension still reaches `save_run`, where the `CHECK` raises
  and rolls the save back (NEW-Y). Typed callers get the value at compile
  time from `mypy --strict`; the rules engine flows its validated
  `RuleConfig` dimension through an explicit, commented `cast`.

## [1.12.1] — 2026-12-15

### Fixed

- **`UNIQUE_TOGETHER` and `FOREIGN_KEY` on an empty table now answer a
  verdict instead of an evaluation error (BACKLOG NEW-P).** The two checks
  rode the column-level batch as scalar subqueries; `SELECT <subquery> FROM
  <empty table>` returns zero rows, so the engine reported
  `'NoneType' object is not iterable` for a table that is simply empty. Both
  now compile to a one-row derived table in the FROM clause — the shape the
  reconciliation rules have used since 1.9.0 — so an aggregate always answers
  exactly one row and an empty table yields its verdict (0 duplicates / 0
  orphans). The two checks pay for a statement of their own; the reads are
  the same work they always were. `CONDITIONAL_NOT_NULL` and all
  column-level rules are unchanged and still batch. Honesty-gate transcript
  in `docs/BACKLOG.md` (NEW-P).
- **A rule file with a dimension outside the closed six no longer runs and
  loses its findings silently (BACKLOG NEW-Q).** `RuleConfig` now refuses an
  out-of-set `dimension` at construction — exact membership in the closed
  set, the runtime twin of `DQMetric.__post_init__` and the same pattern as
  the name-slug validator beside it. The stale `accuracy` spelling was the
  found case: such a file used to load, run, and have its issues dropped at
  persistence while the run reported success. `dqt check` refuses the file
  at load with exit 3; a `profile` run degrades the rules stage to
  `partial` with the dimension named in `stage_errors`. Honesty-gate
  transcript in `docs/BACKLOG.md` (NEW-Q).
- **`RunStore.save_run` no longer swallows constraint violations (BACKLOG
  NEW-Y).** The four inserts moved from `INSERT OR IGNORE` to keyed
  `ON CONFLICT ... DO NOTHING` (targetless for `run_metrics`, whose
  idempotency key is an expression-based UNIQUE index): re-saving a run
  stays idempotent, but a CHECK or NOT NULL violation now raises
  `sqlite3.IntegrityError` and rolls the whole save back — a refused save
  persists nothing. The pipeline contains a persistence failure as
  `StageError(stage="persist")` with `status="failed"`, and the report
  still renders. Honesty-gate transcript in `docs/BACKLOG.md` (NEW-Y).

### Changed

- **`dqt check` exits 3, not 1-with-a-traceback, on an invalid rule file.**
  `load_rules` wraps a rule's pydantic `ValidationError` in a `ValueError`;
  the check handler now converts it to `ConfigurationError` per the NEW-V
  contract — a configuration problem never exits as a data verdict. This
  covers every rule-config validation error (dimension, name, params,
  severity), not just the new dimension guard.

## [1.12.0] — 2026-12-14

### Fixed

- **A filtered `RANGE`/`REGEX` rule could report a false clean bill — the
  filter's bind went to the expression's first placeholder.** Found
  2026-12-14 while building the 1.6c sample extraction, when a filtered
  REGEX rule reported zero violations on a subset with four. The engine
  passed the filter's binds *ahead of* the expression's, but the statement
  text places the SELECT list (the expression's placeholders) before the
  FROM (the derived table's filter placeholder) — so the filter value was
  bound to the range's first bound (or the regex pattern's slot), and the
  subset predicate to a bound meant for a range edge: the filtered
  population came out empty or wrong, and zero violations passed. The
  retry path did not save it — a check run alone carries the same wrong
  order. The fix: a compiled check's `binds` now carries the expression's
  values only; the filter's value lives in a new `filter_binds` field that
  is part of the grouping key (identical filter text with different values
  is identical SQL with different populations — one placeholder holds one
  value), appended after the expression binds in the group statement,
  matching the text order. The same root cause also quietly broke the 1.5b
  sharing promise: two rules with one filter produced a bind-count
  mismatch in the group statement, the retry path ran them alone, and
  "identical filters share the scan" was false in cost though the verdicts
  stayed right — now measured true. Red→green: four new tests in
  `test_rule_filter.py` (hand-counted filtered RANGE/REGEX verdicts, the
  same-filter scan count via `CountingConnection`, the different-filter
  guard) failed before the fix and pass after.

### Added

- **Semantic rule-file validation — Phase 1.5d.** The engine refuses a rule
  whose parameters cannot describe a runnable check, and refuses an
  unsupported key by name; what no layer saw until now was the rule file
  that is *individually* fine but *together* wrong. `validate_rules` (new
  `dqt.semantic` module, exported top-level) looks for exactly three shapes
  and nothing else: **duplicate rule names** (run summaries and issue
  attribution key on the name, so two rules sharing one merge their
  verdicts — flagged across every rule, enabled or not, because the summary
  names disabled rules too), **duplicate rules** (same expression, scope —
  casing-insensitive, the way the engine matches it — and parameters: a
  second verdict for the same evidence; a disabled duplicate is not flagged,
  `enabled: false` being a recorded decision), and **conflicting ranges**
  (two enabled `RANGE` rules over one scope whose intersection is empty —
  no value satisfies both, so every row fails at least one; bounds inclusive,
  one-sided ranges are half-infinite intervals, a filter on either side
  opt-outs because the population differs, and a malformed range is left to
  the engine's named compile-time refusal rather than re-judged). Findings
  are **advisory**: `dqt check` names them on stderr before any database
  work, the run proceeds, and the exit code stays the data's verdict —
  overlap that looks like a mistake may be a decision. Pure: no database,
  no dialect, no I/O. Held by
  `tests/unit/test_semantic_validator.py` (22 tests: every detection with
  its clean control, the disabled/case/malformed edges, detection order, and
  the CLI end-to-end in both directions) plus the surface tests' parameter
  cases for the two new exports.
- **Samples for `UNIQUE`, `REFERENCE` and `REGEX` — Phase 1.6c, and the
  PDF report renders samples.** `params.sample_rows` now covers the six
  expressions whose violating rows the engine can name. UNIQUE's sample is
  a window over the duplicate groups keeping rank > 1 — exactly the
  count's "extra" rows in size, one arbitrary member of each group staying
  behind (no ordering is claimed anywhere in the sample contract); NULLs
  are excluded because the count's `COUNT(col)` never saw them; with
  `approximate` the count is an estimate and the sample is always real
  rows. REFERENCE samples through `violation_condition` — a new field the
  reference fragment carries, built next to the aggregate so sample and
  count cannot drift — over the fragment's own join, projecting explicit
  columns so the reference value column never rides into the evidence.
  REGEX samples through the dialect's own `regex_not_matching_predicate`,
  the same pure function the aggregate's CASE wraps. The table-level
  expressions are refused by name: their verdicts are about a table, not
  rows. The PDF report gains sample blocks under the issues table (the
  decision extracted into `_pdf_sample_sections` — an embedded Unicode
  font writes glyph ids, so a byte-grep test would test the font, not the
  feature). Tests: `test_sample_rows.py` grows to 27 — the extraction
  shapes hand-counted from a new seed (per-group counts that survive the
  unordered page), the reference table's NULL row proving the membership
  predicate stays defined, threshold suppression carrying no sample, the
  PDF sections + size delta, and the CLI export end-to-end.
- **Quarantine for `UNIQUE`, `REFERENCE` and `REGEX` — Phase 1.7b.** The
  fourth cleansing operation now moves the rows of six expressions, not
  three. UNIQUE moves **every member of a duplicate group** — keeping
  "the first" would be an arbitrary, non-reproducible choice about which
  row survives a destructive operation, and the moved set is what a DBA
  can reason about ("all rows whose email appears twice"). REFERENCE
  moves through `ReferenceFragment.violation_condition` over the
  fragment's own join — the same construction the rule engine counts with,
  so the moved set is the counted set *by construction* (and a NULL in the
  reference side cannot make the predicate UNKNOWN; a test asserts the
  quarantine set equals the engine's own `unmatched_count` on one seed).
  REGEX moves through the dialect's own match predicate — on a dialect
  with no regex support the plan fails by name, exactly as the rule engine
  refuses. The fetch projects explicit columns so a joined reference value
  never rides into the move's INSERT. The table-level expressions remain
  out — their verdicts are about a table, not rows — and are refused by
  name. Tests: `test_quarantine_plan_apply.py` grows to 22 (every
  extraction shape hand-counted from a new seed, UNIQUE's revert
  restoring every member, the engine-count drift guard, the table-level
  refusal updated to the shape that stays refused).
## [1.11.0] — 2026-12-14

### Fixed

- **The README was stale in five places, and is current again.** Found in
  the 2026-12-14 documentation pass: the expression count (eight, three
  table-scoped — now thirteen, eight table-scoped), the SQL Server
  read-only story (the pre-probe "DQT emits a RuntimeWarning saying so" —
  the probe arbitrates now: silent when a read-only login is verified, a
  warning naming the permissions when it is not), the shared-scan exceptions
  (REFERENCE alone — now the reconciliation pair and filtered rules pay
  their own scan, and `SCHEMA_MATCH` pays none), the missing feature bullets
  (alerts, candidate rules, the JSON export, quarantine), and the
  documentation table (GETTING-STARTED was missing from it). The same pass
  recorded BACKLOG `NEW-R`: the `Rule` dataclass docstring claims a
  conversion the engine does not perform.

### Added

- **Sample failing rows (`params.sample_rows`) — Phase 1.6b.** A count says
  "seven emails are NULL"; this answers "which seven?". A rule that opts in
  with `params.sample_rows: true` carries up to five rows of its failing
  subset in `evidence["sample_rows"]` when the check fails: one more bounded
  read — `SELECT * … WHERE <the violation> LIMIT 5` through the dialect's
  own `limited_select_sql`, so LIMIT/TOP stays the dialect's business —
  attached to the issue's evidence. The rows flow into the run store, the
  JSON export and the HTML report's issues section without any of them
  knowing what a sample is. The contract: **opt-in per rule** (without the
  flag the evidence is exactly what it was — evidence growth is the rule
  author's decision, not a default); **bounded** (five rows, an arbitrary
  page — no ordering claimed); **matching** (the sample predicate mirrors
  the aggregate's: a filtered rule samples from its subset, RANGE's samples
  exclude NULLs because its count does). v1 covers the expressions whose
  violating rows are a single portable WHERE clause — `NOT NULL`, `RANGE`,
  `CONDITIONAL_NOT_NULL`; UNIQUE, REFERENCE and REGEX are refused by name
  (row-extraction design of their own — parity 1.6c), and a non-boolean
  flag is refused rather than guessed. A failing sample read fails the
  check like any other query failure — a diagnostic extra is not a silent
  second verdict. Held by `tests/unit/sql/test_sample_rows.py` (15 tests:
  each expression's samples hand-counted, the bound, opt-out purity, the
  filter interplay, every refusal, the store/export/report flow, and the
  CLI end-to-end).

## [1.10.0] — 2026-12-14

### Added

- **Row filters (`RuleConfig.filter`) — Phase 1.5b.** A rule can now narrow
  itself to the rows it should judge: `filter: {column, op, value}` with a
  closed operator set (`equals`, `not_equals`, `is_null`, `is_not_null`,
  `greater_than`, `greater_or_equal`, `less_than`, `less_or_equal`) — a rule
  file narrows rows, it does not write SQL. The engine runs the rule's
  aggregates inside a filtered derived table (the reconciliation compiler's
  precedent): a filtered rule pays its own scan, identical filters share it,
  an empty subset is a verdict rather than an error, and percent thresholds
  are of the filtered population. v1 covers the four column-level
  count-based expressions (`NOT NULL`, `UNIQUE`, `RANGE`, `REGEX`); the
  table-level shapes and `REFERENCE` are refused by name rather than
  silently ignoring the key. The model refuses a value on a null operator
  or a missing value on a comparing one at config-load time. The key is
  frozen with a dated comment in `test_config_schema_frozen.py`. Held by
  `tests/unit/sql/test_rule_filter.py` (hand-counted subset verdicts, the
  threshold interaction both directions, every refusal, the CLI
  end-to-end).

- **Quarantine — the fourth cleansing operation (Phase 1.7a).** The Q3
  middle path: rows a rule marks invalid are *moved* to a destination table
  the DBA owns, each carrying its reason, instead of being deleted by a
  tool. `CleansingConfig(operation="quarantine")` takes a `rule` (v1:
  `NOT NULL`, `RANGE`, `CONDITIONAL_NOT_NULL` — the expressions whose
  violating rows are a single portable WHERE clause), a required `reason`
  (evidence, not mystery), and an optional `quarantine_table` (default
  `<table>_quarantined`). DQT performs no DDL — design invariant 3 stands:
  `quarantine_ddl()` generates the destination (the dialect's type-exact
  copy — `SELECT INTO` / CTAS, because a hand-written CREATE from a
  catalogue type name would truncate or round — plus the three evidence
  columns `dqt_quarantine_reason` / `dqt_quarantined_at` / `dqt_plan_id`),
  and plan-time validation refuses a missing or incompatible destination
  with the generated DDL in the error. The move is atomic (INSERT + DELETE
  in the apply transaction); `revert()` restores every row — NULLs
  included — and empties the destination, from the log, which stays the
  source of truth. The NEW-N staleness check covers moved rows (a row that
  exists again makes revert refuse). A new dialect capability,
  `quarantine_table_ddl`, owns the copy and ALTER syntax per engine (T-SQL
  takes no `COLUMN` keyword and its `TEXT` is deprecated; the evidence
  timestamp is an ISO-8601 string on every engine — it sorts, it is
  unambiguous, and it binds without a driver-specific datetime adapter).
  Tables without a primary key are refused (the destination copy carries
  columns, not a physical locator). Held by
  `tests/unit/sql/test_quarantine_plan_apply.py` (17 tests) and the
  `TestQuarantineRoundTrip` class in the live-server round-trip suite.

- **Machine-readable run export (`--json-out`) and the report's Rule
  Verdicts section.** Phase 1.6a of the competitive parity roadmap.
  `export_run_json(result)` serialises the whole `PipelineResult` — identity,
  status, timing, stage errors, tables, metrics, issues and the per-rule
  summaries — as one JSON document with sorted, indented keys so two runs
  diff cleanly; datetimes serialize as ISO-8601 and Decimals as exact
  strings, the policies the rest of the package already follows. `dqt check`
  and `dqt profile` both take `--json-out PATH`; the exit codes are the same
  contract they always were. The HTML report gains a **Rule Verdicts**
  section: one row per rule with target counts, verdict, and the threshold
  tiers its findings reached — and zero-target rules (disabled, or scope
  unmatched) still get their row, because a rule that silently vanished from
  the report is the NEW-Q pattern wearing a different hat. HTML is explicitly
  outside the API freeze, so the section evolves per release. Held by
  `tests/unit/sql/test_run_export.py` (export policies, determinism, section
  rendering, and the CLI in both exit-code directions). Bounded failing-row
  samples (1.6b) are engine work and deferred with reasons in the parity
  roadmap.

- **Two-tier threshold ladders and rule suppression (`thresholds`,
  `enabled`).** Phase 1.5a of the competitive parity roadmap: a rule no
  longer has to fire on its first violation. `RuleConfig.thresholds`
  (new `RuleThresholds` model) tiers a count-based rule's verdict —
  reaching the fail bound reports at the rule's severity, reaching only
  the warn bound reports at `"warning"`, zero violations always pass,
  bounds are inclusive. Bounds are counts (`warn_at`/`fail_at`) or
  percentages of the population the check evaluates
  (`warn_percent_at`/`fail_percent_at`; for `REFERENCE` that population is
  the non-NULL checked count). The ladder applies to the eight count-based
  expressions, with count bounds only for the three table-level ones whose
  aggregates compute no row count; expressions with their own knob
  (FRESHNESS, ROW_COUNT, SCHEMA_MATCH, the reconciliation pair) refuse the
  key by name instead of ignoring it. Malformed ladders — empty, two bounds
  on one tier, boolean/negative bounds, inverted same-kind — are config
  errors (exit 3) via pydantic, not runtime surprises. `RuleConfig.enabled`
  skips a rule before any compile; the run summary still names it with
  zero targets, because a disabled rule is a decision the rule file
  recorded and silence would repeat NEW-Q. The CLI payoff, tested
  end-to-end: a warn-tier finding passes a `--fail-on error` gate and
  fails `--fail-on warning` (exit 2, the existing `WARNING_FINDINGS`
  contract — the ladder feeds it, does not redefine it). Both keys are
  frozen with dated comments in `test_config_schema_frozen.py`. Held by
  `tests/unit/common/test_rule_thresholds_models.py` and
  `tests/unit/sql/test_threshold_rules.py`.

- **`dqt suggest-rules` — candidate rule generation from a profile.**
  Phase 1.4 of the competitive parity roadmap: the engine behind the new
  CLI subcommand reads what the single-pass profiler already measured and
  proposes the rules that would keep it measured — `NOT NULL` for a column
  with no NULLs today, `UNIQUE` for a column whose values are all
  distinct, `REFERENCE` (inline values) for a string enum of at most 20
  distinct values, `RANGE` with the observed bounds for a numeric column.
  The design is borrowed from Deequ's constraint suggestions and dqx's
  semantic-aware profiling (design study only — its license forbids code
  reuse), including the conflict rule: a unique column is never also
  proposed as an enum. The output is **a file for a human to review** —
  every suggestion carries `severity: warning`, nothing is applied, and
  the file round-trips through `load_rules`. v1 boundaries, documented in
  the module: string enums only (a stringified reference list is compared
  against numeric columns by engine-dependent coercion — verified on
  SQLite via affinity, unverified elsewhere, so numeric enums are skipped
  rather than guessed); no FRESHNESS suggestions (no defensible default
  threshold); no type rules (the closed set has no type expression). Held
  by `tests/unit/test_suggest_rules.py` (25 tests: pure derivation
  branches, enum fetch boundaries with real values, the load round-trip,
  and the CLI in both output modes) plus real CLI runs with exit codes
  checked.

- **Volume, freshness and schema verdicts (`FRESHNESS`, `ROW_COUNT`,
  `SCHEMA_MATCH`).** Phase 1.3a of the competitive parity roadmap: three
  more table-level expressions, closing the set at thirteen. `FRESHNESS`
  compares the newest value of a timestamp column against `max_age` +
  `unit` (minute/hour/day); naive timestamps are read as UTC (DQT's
  reference frame), SQLite dates are ISO-8601 text, an empty table is a
  finding ("data is not arriving") rather than a crash, and a type the
  dialect refuses MAX over is an error issue. `ROW_COUNT` is an absolute
  `min`/`max` range — with neither bound the rule is refused, because a
  range that checks nothing is a false clean bill. `SCHEMA_MATCH` compares
  the two tables' discovered column metadata with **no query at all**:
  columns missing from the target, extra columns in the target, and type
  mismatches (leading type token — `VARCHAR(50)` matches `VARCHAR(100)`).
  `DATE_GAP` is deliberately absent: it needs dialect-level date functions
  and settled weekend/holiday gap semantics, and is recorded as parity
  1.3b rather than shipped half-right. Held by
  `tests/unit/sql/test_volume_freshness_schema_rules.py` (28 tests,
  including the CLI end-to-end through `dqt check`).

## [1.9.0] — 2026-12-13

### Added

- **Cross-table reconciliation rules (`ROW_COUNT_MATCH`, `AGGREGATE_MATCH`).**
  Phase 1.2 of the competitive parity roadmap: a rule now compares one table
  against a reference table -- row counts, or SUM/AVG/MIN/MAX/COUNT of one
  column -- with an explicit `tolerance` (absolute) or `tolerance_percent`
  (of the reference value); absent, the comparison is exact. The statement
  shape -- one-row derived tables CROSS JOINed -- answers even when the
  tables are empty, deliberately avoiding the zero-rows trap that makes the
  existing scalar-subquery table checks error on empty tables (recorded as
  NEW-P, not fixed here). Aggregate evidence is coerced to JSON-safe values
  at the source -- a PostgreSQL `SUM(numeric)` arrives as `Decimal` and is
  stored as its exact decimal string, the NEW-AF class -- and `RunStore`
  now serialises issue evidence with `default=str` as defence in depth. The
  closed set stays closed: unknown aggregates, unknown columns, and
  non-numeric tolerances (including `true`, a YAML typo that would otherwise
  mean tolerance 1) are error-severity issues before any query runs.
  Held by `tests/unit/sql/test_reconciliation_rules.py` (tolerance
  semantics unit-tested directly, the whole rule path end-to-end through
  `dqt check` against a real SQLite file) and by
  `TestReconciliationAcrossPostgresql` / `TestReconciliationAcrossSqlServer`
  in the integration suites, which run in CI against live servers.

- **Outbound alerts for completed runs (`dqt.alerts`, config key `actions`).**
  Each action is a named webhook with a trigger condition (`all`,
  `on_failure`, `on_critical_failure`, `warning`) evaluated against the run's
  status and its issues' severities. The payload is bounded (ten issues
  maximum), carries a `text` line Slack and Teams render natively, and the
  configured URL is treated as a credential: masked in every error path, so a
  webhook token never reaches a log. Delivery is best-effort and reported on
  stderr; the exit-code contract is unchanged — a webhook that stopped
  answering is an operations problem, not a data-quality finding.
  `dqt profile` and `dqt check` both fire the configured actions. Stdlib-only
  (`urllib.request`); no new dependencies. Held by
  `tests/unit/test_alerts.py` (trigger ladder both directions, payload
  bounding, URL masking from both sides, delivery outcomes, a live localhost
  HTTP server end-to-end, and a full CLI run), plus the frozen-schema,
  config-round-trip and public-surface tests.

### Fixed

- **`revert()` no longer overwrites post-apply edits (`NEW-N`).**
  `cleanse_apply` refuses a plan whose fingerprint drifted, but `revert`
  replayed its log unconditionally: a DBA who applied a plan, hand-fixed
  something, then reverted had the hand fix silently overwritten by the
  plan's recorded before-values — destroying work that exists in no log,
  while the revert itself reported success. Now every log entry is checked
  against the live data before anything is written: a value change must
  still hold the value the plan wrote (compared in SQL, so the column's own
  affinity governs, and NULL-safe), and a deleted row must still be absent.
  Any mismatch raises `CleansingError` naming up to five changed entries;
  nothing is written. Owner decision 2026-12-13: hard refusal — not
  warn-and-proceed, and no `force` escape hatch. The honesty-gate
  transcript (red → fix → green) is in `docs/BACKLOG.md`; held by
  `tests/unit/sql/test_revert_stale_check.py`.

- **Profiling was broken on both production dialects (`NEW-AF`).** Seven
  confirmed defects, all reproduced live -- SQL Server ones on a real SQL
  Server 2022 instance.

  **A run over a column holding a `Decimal`, a date/datetime/time, raw bytes,
  or a UUID lost the whole run.** `SqlProfiler.build_metrics` copied the raw
  driver value straight into `DQMetric.metadata`, and `RunStore._metric_row`
  called `json.dumps` on it with no `default`. The `TypeError` happened
  inside `_persist`, outside `run()`'s stage guards -- every stage had
  already succeeded, and nothing was stored, and no report was written.
  Fixed with a small helper that turns a driver value into one `json.dumps`
  accepts (`Decimal` to its exact decimal string, a temporal value to
  `isoformat()`, binary to a bounded hex preview, anything else to `str()`)
  applied where metric metadata is built, plus `RunStore` now serializes
  metadata with `default=str` as defence in depth against a future producer
  that forgets to.

  **PostgreSQL: profiling failed outright on an ordinary schema.**
  `SqlProfiler._is_text_like` inferred "text" from "orderable but not
  numeric", which caught `date`, `timestamp`, `time`, `interval`, `boolean`
  and `uuid` too, and asked for `COUNT(DISTINCT LOWER(TRIM(col)))` over them.
  PostgreSQL has no implicit cast from any of those to `text`, so the
  table's one aggregate query failed. `money`, `boolean` and `uuid`
  additionally have no `AVG`/`MIN`/`MAX` of their own, which raised on top
  of that.

  **`COUNT(DISTINCT ...)` was asked of types that cannot be compared for
  equality at all** -- PostgreSQL's `json` and its geometric types
  (`point`, `line`, `lseg`, `box`, `path`, `polygon`, `circle`); SQL
  Server's `text`, `ntext`, `image`, `xml`, `geography`, `geometry`. A
  single such column failed the whole table's query, not just that
  column's statistic.

  **SQL Server: `MIN`/`MAX` over `bit` raised `Msg 8117`.**

  **SQL Server: a bare `AVG` over an integer column was wrong twice over.**
  It truncates towards the integer (`AVG(1, 2)` reported `1`, not `1.5`),
  and it can overflow its accumulator once the sum passes the `int` range
  (`Msg 8115`) -- reachable on a perfectly ordinary running total.

  Fixed by asking the dialect two further, separate questions it had never
  been asked before: `supports_distinct(data_type)`, for whether a type can
  be compared for equality at all, and `is_text_type(data_type)`, for
  whether it genuinely stores character data -- replacing the
  `_is_text_like` inference entirely. A third method, `mean_expression`,
  lets the dialect decide *how* to average: PostgreSQL casts `money`
  through `NUMERIC`, and SQL Server casts every mean-supporting type through
  `FLOAT` so an integer column neither truncates nor overflows.

- **A stale document corrected, and two defects recorded rather than fixed.**
  `docs/00-START-HERE.md` §3.1 claimed the six quality dimensions include
  "accuracy"; the closed set (`common/models.py::DQDimension`, mirrored by
  the storage `CHECK`) has always been completeness, validity, uniqueness,
  consistency, referential_integrity, timeliness. The document was the stale
  side — and a rule file written from it would run normally and then have
  its findings **silently dropped at persistence** (`INSERT OR IGNORE` +
  `CHECK` violation, the NEW-Y mechanism). The document is corrected in
  this release. Two defects found along the way are recorded in
  `docs/BACKLOG.md` and deliberately **not** fixed here (owner decisions):
  NEW-P — table-level rules (`UNIQUE_TOGETHER`, `FOREIGN_KEY`) error on
  empty tables instead of returning a verdict; NEW-Q — the silent drop
  above, with two candidate fixes (a compile-time dimension guard vs.
  storage honesty) whose blast radii differ.

### Changed

- **A text column's distinct count is now byte-exact, regardless of the
  column's own collation (`NEW-AF`).** `COUNT(DISTINCT col)` used to run
  under the column's own collation, so on a case-insensitive one -- SQL
  Server's default `*_CI_AS` collations, or a SQLite column declared
  `COLLATE NOCASE` -- `'Tehran'` and `'tehran'` were already one value to
  the raw count itself. The raw and folded distinct counts then collapsed
  together, and consistency reported a perfect, false `1.0` exactly where
  two spellings of the same value should have been flagged. A new dialect
  method, `exact_text_expression`, forces a byte-exact comparison
  (`COLLATE BINARY` on SQLite, `CAST(... AS TEXT) COLLATE "C"` on
  PostgreSQL, `CAST(... AS VARBINARY(MAX))` on SQL Server) for the raw
  count, so it now means the same thing on every column of every dialect.
  This can change a previously-reported consistency score of `1.0` to a
  lower one on a case-insensitive column that actually holds spelling
  variants -- the score was wrong before, not the data.

- **SQL Server `read_only=True` connections are probed, not warned about
  blindly.** `get_connection` now asks the server (`fn_my_permissions` at
  the database scope) what the login may actually write, and the finding
  arbitrates the warning: a verified read-only login opens **silently**
  (silence means the guarantee is real on that connection), a writable one
  gets a `RuntimeWarning` **naming the permissions it holds**, and a probe
  that cannot run falls back to the plain advisory warning — a probe must
  never break opening a connection. The warning used to fire unconditionally,
  even on protected connections: warning fatigue, and the day it matters it
  gets missed. The "warn before the driver is even needed" contract is
  retired — a probe needs a connection — and what replaces it is this: a
  failed advisory connection always raises. `Dialect.probe_read_only` is a
  new dialect capability; SQLite and PostgreSQL return `None`, driver-
  enforced dialects having nothing to ask. Held by
  `tests/unit/sql/dialects/test_readonly_probe.py` (8 tests) and
  `tests/integration/test_mssql_readonly_login.py` (3 tests, live server,
  both directions: a `db_datareader`+`VIEW DEFINITION` login is verified,
  opens silently, and a write through it is refused at the server; the admin
  login is warned at with its permissions named). The recipe ships as
  `examples/mssql_read_only_login.sql`.

## [1.8.0] — 2026-09-07

### Added

- **A columns screen, and drift on the dashboard (`NEW-AE`).** DQT gained
  minimum, maximum, mean, distinct counts, semantic types and drift between
  `1.1.0` and `1.7.0`, and **none of it reached the HTML screens**. The JSON
  endpoints carried it the whole time; the surface a DBA actually watches did
  not, which is awkward for a tool whose stated differentiator is DBA-first
  framing.

  `/ui/runs/{run_id}/columns` shows every profiled column with its statistics,
  and the run screen now leads with **what got worse since the previous run** --
  the question someone opens a dashboard in the morning to answer.

  A run with no predecessor renders no drift panel rather than an empty one:
  "nothing changed" and "there was nothing to compare against" are different
  claims, and `F8` is careful to distinguish them.

### Fixed

- **The columns screen reported every semantic type as `n/a`.** It read the
  type from the completeness metric, which never carries one -- classification
  writes it onto the *validity* metric. Wrong in the way that looks like a
  disabled feature. Found by looking at the rendered page rather than by a
  test.

### Added

- **A printable PDF report (`F12`) -- the capability floor is now 15 of 15.**
  `dqt profile --pdf`, or `generate_pdf_report()` from Python.

  **Behind the `pdf` extra** (`pip install "dqt[pdf]"`). Every PDF library is
  heavy, and a lean dependency footprint is one of only three differentiators
  `dqt_competitors.md` credits DQT with -- so nobody who does not want a PDF
  pays for one. Without the extra, `--pdf` names what to install rather than
  failing with a bare `ModuleNotFoundError`.

  **Persian renders correctly**, as joined letters in the right order. The font
  the HTML report already embeds is reused, converted from `woff2` at runtime
  by `fonttools` -- which the PDF backend already depends on -- so no second
  font asset ships and the two reports cannot disagree about which typeface
  they are. The tests read the PDF back through a real parser, because the
  failure that matters is a file that looks right on screen and copies as
  mojibake.

  **The content is shared, not duplicated.** Both renderers consume one
  `column_rows()` builder returning a named structure, so a statistic added
  later cannot reach one report and not the other -- and cannot silently shift
  by one position in a shared list of anonymous values.

## [1.7.0] — 2026-09-07

### Added

- **Missingness co-occurrence patterns (`F11`).** Profiling reported how much
  is missing per column; it now optionally reports *what is missing with
  what*. Three columns each 20% NULL might be one upstream feed dropping all
  three from the same fifth of rows, or three unrelated gaps -- the null counts
  are identical either way.

  One bounded `GROUP BY` per table over a per-row null signature, materialising
  nothing. **Off by default**, because it costs a second scan on top of
  profiling's.

  Rows missing nothing are excluded -- they are the largest group on a healthy
  table, so reporting the most common pattern without excluding them would
  report "nothing is missing" as a problem everywhere. Single-column patterns
  are excluded too: that is the null count restated.

  **The boundary with `missingly` is deliberate.** That package *infers the
  mechanism* -- `mcar_test` asks whether missingness is random, a statistical
  inference over a DataFrame. This *counts co-occurrence*, which is a `GROUP
  BY` and asserts nothing about why. DQT reports the pattern; missingly
  explains it.

## [1.6.0] — 2026-09-07

### Added

- **Drift detection; `monitor()` is no longer a pass-through (`F8`).** It has
  returned its input unchanged since the pipeline was built, which made
  Monitoring a named facet that did nothing.

  Every metric now records how far it moved since the previous run against the
  same store. A **fall** past a configured `max_score_drop` is reported as an
  issue; without that setting the movement is recorded and nothing is judged --
  a score that swings ten points a day is alarming on a customer table and
  normal on a staging table that is truncated and reloaded.

  **An improvement is never reported.** A tolerance on the absolute change is
  the natural implementation and would alert whenever the data got cleaner.

  **A first observation has no drift, not zero drift.** Zero would put a flat
  line on the left edge of every trend and make a column first seen today
  indistinguishable from one stable for a year.

  Tables drift as well as columns, because `F7` scores them.

  This needed **no schema change**: `run_metrics` already carried a metric's
  identity and already had a unique index on it. A second index was added for
  the query shape, which changes no stored data.

### Fixed

- **The HTML report crashed on an issue with no dimension.** `sorted()` over
  the issue-by-dimension counts compared `None` against `str`. Latent until a
  drift finding about a raw measurement produced one.

### Added

- **Dimension scores rolled up to table and run (`F7`).** Per-column scores
  arrived with `F1`, `F2` and `F3`. Per-table did not exist, and the run-level
  number existed only as a read query -- `RunStore` averaged the column rows on
  the way out.

  Moving it into the metrics is the point. A rollup that lives in a read query
  cannot be trended (`run_metrics` is what the history reads), cannot answer
  "which of my forty tables is worst on completeness", and has to be
  re-derived by every JSON consumer that is not the dashboard.

  **The run-level number did not move.** It is the mean over columns, as
  before -- not the mean of table means, which would weigh a one-column lookup
  table equally with a forty-column fact table and quietly change every chart
  already drawn.

  Rolled-up rows declare their `scope` and how many scores they averaged: a
  mean over one column and a mean over forty read identically otherwise.

  `average_score_by_dimension` now reads the rollup instead of averaging, in
  one statement, **falling back to the old average for runs stored before
  this**. Without the fallback every historical run in an existing store would
  lose its dimension scores -- which is deleting history, just less obviously.

## [1.5.0] — 2026-09-07

### Added

- **Table-level rules (`F5`).** Every rule DQT could express was about one
  column. Three new expressions are scoped to a table and compiled once per
  table rather than once per column:

  - **`UNIQUE_TOGETHER`** -- a composite key the schema does not declare.
    `(order_id, line_no)` cannot be expressed as two column rules: `order_id`
    repeats legitimately, `line_no` repeats legitimately, and only the pair is
    a constraint.
  - **`FOREIGN_KEY`** -- referential integrity *declared* rather than
    discovered. `F2` finds orphans behind constraints the database enforces;
    this finds them behind the relationships it does not, which is where they
    accumulate, since an undeclared relationship is the one nothing was
    protecting.
  - **`CONDITIONAL_NOT_NULL`** -- "when `status` is `shipped`, `shipped_at`
    must be set", the shape most real conditional constraints take.

  **None takes SQL from the user.** Identifiers go through the dialect's
  quoting path *and* are checked against the table's columns, because quoting
  alone would let a typo reach the driver and fail mid-scan as a database
  error rather than the configuration mistake it is. Values are bound
  parameters. A rule carrying a raw predicate would be more expressive and
  would hand a config file the ability to run arbitrary SQL; that stays
  undecided in `docs/BACKLOG.md` §3 rather than being settled by
  implementation.

  Cost is unchanged: table-level checks ride in the same statement as the
  column-level ones, as scalar subqueries. No rule gets a scan of its own.

### Fixed

- **A rule file named twice was loaded twice.** Passing `--rules r.yaml`
  alongside a config listing `r.yaml` in `rule_files` evaluated every rule
  twice and counted every violation twice. Nothing errored and the numbers
  looked plausible -- a doubled duplicate count is still a duplicate count.
  Paths are resolved before comparison, so `rules.yaml` and `./rules.yaml`
  are recognised as one file.

## [1.4.0] — 2026-09-07

### Fixed

- **Config-file keys were silently dropped by the CLI (`NEW-AC`).**
  `_build_pipeline_config` enumerated the five keys it forwarded, so every key
  added to `DQPipelineConfig` afterwards was parsed and ignored: `sampling`
  since `1.1.0`, `profiling` and `classification` since `1.2.0`.

  **This means the sampling feature shipped in `1.1.0` never worked from a
  config file.** Its unit tested the pipeline object directly, so the only path
  a DBA actually uses was never exercised. A user writing `sampling: {limit:
  5000}` got a full scan and numbers that looked exactly like the ones they
  asked for, with no error.

  The builder no longer enumerates. The file is handed to the model, which
  knows its own fields -- and `extra="forbid"` now sees a misspelled key
  instead of ignoring it, so `exclude_tabels` fails loudly rather than letting
  DQT profile every table the author meant to skip.

### Added

- **Validity and timeliness diagnostics -- all six dimensions now (`F3`).**
  `DQDiagnostics` produced one of six when this work began.

  These last two differ in kind from the other four, and DQT says so rather
  than guessing. A NULL is a NULL whatever the table is for; whether `"n/a"` is
  a valid email depends on what the column is *for*, and whether a 90-day-old
  table is stale depends on whether it is a ledger or an archive.

  **Validity** is measured when classification supplies an expectation -- a
  column recognised as email at 75% has 25% that are not emails. A column
  classified `unknown` is skipped rather than reported wholly invalid, which
  would make free-text columns the worst-scoring thing in every database.

  **Timeliness** reports the age of the newest row as a *measurement* always,
  and scores it as a *judgement* only against a configured `max_age_days`.
  `DQMetric` carries exactly one of `metric_name` or `dimension` precisely so a
  number and a verdict cannot be confused.

- **Uniqueness and consistency diagnostics (`F3`, four of six dimensions).**
  `DQDiagnostics` produced one of six; it now produces three, and
  `referential_integrity` makes four. Both new ones come out of the profiling
  pass that was already happening.

  **Uniqueness** compares the distinct count against the **non-NULL** count.
  Comparing against the row count instead reports every nullable column in the
  database as having duplicates.

  **Consistency** asks a different question, and keeping it separate is the
  point: `"Tehran"`, `"tehran"` and `" Tehran "` are one city recorded three
  ways, and the distinct count cannot see them because they genuinely are
  distinct. Two rows both saying `"Shiraz"` are the opposite -- duplicated and
  perfectly consistent. It costs one aggregate, asked of the dialect because
  `TRIM` arrived in SQL Server only in 2017.

  Each produces a metric whether or not it finds anything: a dimension with no
  metric renders as "not measured", which is indistinguishable from
  measured-and-fine.

- **Foreign-key discovery and orphan-row detection (`F2`).** Schema discovery
  now reads foreign keys alongside columns, on the same connection, on all
  three engines. Orphan rows -- rows whose reference names a parent that does
  not exist -- are counted with one `COUNT(*)` anti-join per key, materialising
  nothing.

  Two properties in that query are load-bearing. **Composite keys are matched
  whole**: comparing column by column reports a row as satisfied when only half
  of it matches, which is a clean database that is not clean. And **a NULL
  foreign key is not an orphan** -- a row with no reference references nothing,
  which the null count already answers; counting it otherwise would inflate
  every orphan count on every nullable key in the database.

  Results surface as the `referential_integrity` dimension, which the dashboard
  had rendered "not measured" since it was built. A metric is produced for every
  key whether or not orphans are found: an intact relationship scoring 1.0 and a
  relationship nobody checked are different answers.

## [1.3.0] — 2026-09-07

### Added

- **`dqt serve` and `dqt check` (`F14`).** The CLI had one subcommand, which
  meant starting the dashboard required a `uvicorn` invocation -- out of reach
  of the DBA the dashboard is for -- and left the loopback rule unenforceable.

  **`dqt serve` makes that rule a refusal.** It binds `127.0.0.1` and refuses
  any address other machines can reach, exiting `3` *before anything binds*,
  unless `--allow-unauthenticated-remote-access` says something authenticates
  in front of it. What the dashboard serves is not the stored numbers so much
  as the schema behind them -- table names, column names, and a ranked list of
  where the data is weakest -- without a login.

  **`dqt check`** evaluates rules and nothing else. Rules need discovered
  tables rather than profiles, so it computes no column statistics, which is
  the only reason it is worth having as a separate CI step. Running it with no
  rules exits `3`: a gate that checks nothing must not report success.


- **An exception hierarchy rooted in `DQTError` (`DQT-09`).** The last open
  task on the authoritative roadmap's DQT track. Every module raised built-in
  `ValueError` and `ImportError`, so a caller had no way to ask the question
  that matters in a scheduled job: *did DQT fail, or did Python?*

  `DQTError` is the root, with `ConfigurationError` (and its narrower
  `ConnectionConfigError`), `RuleEvaluationError`, `CleansingError` and the
  existing `ReadOnlyViolationError` beneath it.

  **Every new type also inherits the built-in it replaced**, so a caller
  catching `ValueError` around `cleanse_apply` keeps working. Without that,
  making the types more specific would have been a breaking change dressed as
  a minor -- an exception type is as much a part of the public surface as a
  signature.

  Argument errors deliberately stay `ValueError`: a score outside `[0, 1]`
  handed to `viz.score_bar` is a bug in the caller's code, not a data-quality
  condition, and wrapping it would tell a scheduled job the data had a problem.

## [1.2.0] — 2026-09-07

### Added

- **Semantic column typing now runs (`F10`).** `classification.py` has been
  real, locale-aware, tested and publicly exported for some time, and nothing
  called it: `ColumnResult.semantic_type` was hard-coded to `None` at the one
  place it is constructed. It is now a pipeline stage, and the answer reaches
  the HTML report beside the column's database type.

  **Off by default**, and the reason is what it reads rather than what it
  costs. It is the only stage that pulls real values into Python -- a checksum
  cannot be evaluated on an aggregate -- and the validators recognise national
  IDs, IBANs and phone numbers, so the stage is most useful exactly where the
  values are least suitable for copying. Enable it with the new
  `ClassificationConfig`. When enabled it costs one bounded query per table.

- **Column statistics: minimum, maximum, mean and distinct count (`F1`).**
  Profiling produced a NULL count and a row count; it now produces five
  statistics per column, and still in **one aggregate query per table**
  whatever the column count. Two tests count the statements SQLite actually
  executes, because a per-column implementation returns identical numbers and
  only the clock would tell.

  `MIN`/`MAX`/`AVG` are asked for only where the column's type supports them,
  and the **dialect** decides that: `TEXT` is SQLite's ordinary string type and
  orders fine, while on SQL Server `text` is the deprecated LOB type and `MIN`
  over it errors. Without the gate, `AVG` over text raises on PostgreSQL and
  silently returns `0.0` on SQLite -- a wrong mean being worse than an absent
  one, since a reader cannot tell it from a column that genuinely averages
  zero.

  Distinct counting is on by default and can be declined through the new
  `ProfilingConfig`, because it is the one statistic that can cost real memory
  server-side. Where a dialect offers an estimator (`APPROX_COUNT_DISTINCT` on
  SQL Server) it can be requested; the profile records whether the number is an
  estimate, set from what was built rather than what was asked for.

  The statistics reach the metric metadata and the HTML report, not only the
  profiler -- a statistic that stops at the profiler is the failure `F10` is
  currently recorded as.

### Fixed

- **`ColumnResult.db_type` reported the Python class name (`NEW-AB`).** Every
  column came back as `"ColumnProfile"` in a field documented as the column's
  database type, on the public model the JSON API serves. Found while
  threading the real type through for classification. It had survived because
  nothing rendered the field -- an unrendered value is one nobody can falsify,
  so the report now shows it.

### Changed

- **The architecture and performance rules now live in `AGENTS.md` (`NEW-AA`).**
  Twelve tracked files -- shipped source, the CI workflow, `tools/arch_audit.py`,
  tests and docs -- cited an untracked local instruction file by name, nineteen
  times, as the authority for those rules. The rules therefore had no tracked
  home: someone cloning the repository could read `arch_audit.py` saying it
  enforces rules "stated in prose" in a file that is not there. The rules moved
  into `AGENTS.md` and the citations now point at it. A test holds the line.

### Documentation

- **`docs/GETTING-STARTED.md` (`DOC-06`).** A first-run guide for standing DQT
  up against a real database. Every command in it was run before it was written
  down, which corrected two claims: warning-severity findings exit `0` under the
  default `--fail-on error`, and SQL Server's `Encrypt=yes;TrustServerCertificate=no`
  default fails against the self-signed certificates common on internal servers.

- **`docs/ROADMAP-FLOOR-15.md` (`DOC-07`).** A sequenced plan to DQT's own
  capability floor, recording that the authoritative roadmap contains no task
  for any floor item and that `DQT-09` is genuinely still open.

- **Entry documents corrected to the code (`DOC-05`).** `README.md` announced
  `1.0.0`, advertised Python 3.11-3.12 while CI tested 3.14, showed a 90%
  coverage gate against a configured 95, and denied per-stage error handling the
  pipeline has had since `NEW-B`. `docs/00-START-HERE.md` and
  `docs/CONVENTIONS-DQT.md` still called the project pre-alpha, and
  `pyproject.toml` classified a frozen 1.x API as `Pre-Alpha`. The SQL Server
  dialect still described itself as never having run against a real server,
  which `GATE-02` stopped being true.

## [1.1.0] — 2026-09-06

### Added

- **Profiling honours `SamplingConfig` (`NEW-Z`).** The key `1.0.2` had to
  document as ignored now works, end to end from the config file. Each
  dialect builds its own sampled table reference — `LIMIT` on SQLite and
  PostgreSQL, `TOP (n)` on SQL Server, `ORDER BY RANDOM()` versus `NEWID()`
  for a random sample — and profiling's single aggregate query runs over it.

  **Rules never sample, deliberately.** A profile is a *description*; a rule
  is a *verdict*. "No duplicates" read off a sample means "none among the
  rows I looked at" — the false clean bill of health `DQT-04` and `GATE-02`
  exist to prevent.

  **Every sampled profile says so**, carrying its strategy and limit, for the
  same reason `UNIQUE`'s evidence carries `approximate`.

  **`seed` is refused for a random sample rather than ignored.** No dialect
  can seed one inside a single scalar subquery. With `first_n` it is accepted
  and harmless, because that sample is already reproducible.

  `docs/ROADMAP-2.0.md` had placed this in `2.0` on the grounds that it needed
  a new store column. It did not — `metadata` already existed — so the entry
  is corrected in place rather than quietly dropped.


## [1.0.3] — 2026-09-06

### Fixed

- **`RunStore` never closed a connection (`NEW-T`).** Every method used
  `with self._connect() as conn:`, and in `sqlite3` that context manager is a
  **transaction**, not a close — it commits or rolls back and leaves the
  connection open. Each call leaked one until garbage collection. All sixteen
  call sites now go through `_transaction()`, which owns both: the inner
  `with conn` commits or rolls back, and only then does `finally` close.
  **Reversing that order would close before the commit and lose the write
  silently**, so a test asserts it from inside the connection wrapper.

  The suite's `ResourceWarning` count went from 404 to **zero**. Cost was
  bounded while the store was a local file in a short-lived process; it stops
  being bounded when `dqt.ui.api` is served for real, because that opens one
  per request.


## [1.0.2] — 2026-09-06

### Fixed

- **`SamplingConfig`'s docstring described SQL DQT never generates
  (`NEW-X`).** It said DQT "can sample rows instead of scanning full tables"
  and named `TABLESAMPLE`, `ORDER BY RANDOM()` and `LIMIT`. Nothing under
  `src/dqt` reads the setting — a run configured with `sampling` does a full
  scan.

  Worse than a stale docstring, because the config schema is **strict**: an
  unknown key is refused, so `sampling` being *accepted* reads as a promise
  that it works. A key DQT refused would tell the user immediately; a key it
  accepts and ignores tells them nothing, and they believe their overnight
  job sampled.

  The type stays in the public API — removing it would be a major break, and
  it is the right shape for the feature. The docstring, the README and a test
  now say it is not honoured, and that test **fails the day sampling lands**,
  so the caveat cannot outlive the limitation.


## [1.0.1] — 2026-09-06

### Fixed

- **A config problem exits `3`, not `1` (`NEW-V`).** A missing config file, a
  file that would not parse, and a YAML file with no parser installed all
  exited `1` — which the contract defines as "at least one `error` finding".
  A CI pipeline branching on it read *your data has errors* when the truth
  was that DQT never opened the database and a path had a typo. The two
  demand opposite responses. A patch rather than a major, per
  `docs/API-STABILITY.md` §3: the docs already said `3` and the code
  disagreed with them.

  Worth saying plainly — **`1.0.0` froze a surface with an untested corner.**
  `test_exit_codes.py` covered `decide_exit_code`, which needs a finished
  run; these paths exit before a pipeline exists, and nothing reached them.

- **CI enforced a coverage floor of 80 while `pyproject.toml` said 90
  (`NEW-W`).** `pytest --cov-fail-under=80` on the command line beats the
  config file, so every local run used one number and CI used another. The
  flag is gone, `pyproject.toml` is the single authority, and a test forbids
  the override coming back.

### Changed

- **The coverage floor is 95%**, at the owner's instruction, now that the
  suite measures 95.68%. A floor below what the suite already achieves is a
  record of where the floor used to be, and permits a regression nobody would
  otherwise accept.


## [1.0.0] — 2026-09-06

**`1.0.0` means one thing: the public API will not break without a major
version.** Everything else DQT might claim about maturity is marketing unless
it reduces to that promise being kept — `docs/PROPOSAL-v1.0-roadmap.md` §1
says so, and this release is that document's five hard gates being met rather
than a feature count.

| # | Gate | Met by |
|---|---|---|
| 1 | Live database servers run the suite in CI | PostgreSQL **and SQL Server** service containers, each running the dialect suite, the four-hash read-only proof and the cleansing round trip |
| 2 | A third dialect shipped | `dqt.sql.dialects` with SQLite, PostgreSQL and SQL Server behind one protocol |
| 3 | A benchmark suite with published budgets | `benchmarks/`, with a committed run measured against `budgets.py` and checked in CI as evidence |
| 4 | API freeze: written deprecation policy and a changelog | `docs/API-STABILITY.md` and this file |
| 5 | An explicit decision on every facet | `docs/CONVENTIONS-DQT.md` §2 has no row reading "not started" |

### What is frozen

Four surfaces, each held by a named test rather than by a promise in prose:

- **`dqt.__all__`**, asserted by equality — a name added by accident fails as
  loudly as one removed on purpose.
- **The CLI's flags and exit codes.** A CI pipeline is scripted against them,
  and a changed exit code changes whether a build goes red.
- **The config file**, keys *and* defaults — and unknown keys are now refused
  rather than ignored.
- **The six JSON endpoints.** The HTML screens are deliberately **outside**
  the freeze: their URLs are stable, their markup is not, because freezing
  markup would make a clearer table a breaking change.

### Why there was no `0.9.0`

The ladder's `v0.9` rung is a *freeze candidate*, and its gates are met:
`ARC-01` and `DOC-02` landed, and both audits run with **no baseline at
all**. It was not tagged, because the only thing a release candidate provides
is time for people to evaluate it before the promise binds — and cutting one
minutes before `1.0.0` would be a tag pretending to be a soak period. The
gates are listed here instead of being performed.

### ⚠️ Upgrading from `0.5.0`

- **Unknown config keys are now an error.** They were silently ignored, so
  `exclude_tabels` parsed cleanly and DQT profiled every table the author
  meant to skip. If a config has a typo, this release will tell you.
- The run store is unchanged since `0.5.0`; no action needed if you already
  recreated it.



### Added

- **The config-file schema is frozen, and now refuses unknown keys.** The
  accepted keys of all five config models are pinned by name and by equality,
  and their defaults with them. Unknown keys used to be **silently ignored**:
  `exclude_tabels` parsed cleanly and DQT profiled every table the author
  meant to skip. `read_only` is the reassuring case rather than the
  representative one — its default is already `true`, so misspelling it fails
  safe; every other key failed in the direction of doing *more* than was
  asked. Fixing this after `1.0.0` would break configs that currently parse,
  which is why it belongs in the freeze candidate.
- **The documented surfaces are held by tests.** Every symbol in
  `dqt.__all__`, every CLI flag (including that a closed-choice flag names its
  choices) and every `dqt.ui.api` function is checked for documentation.

- **An architecture gate (`ARC-01`).** `tools/arch_audit.py` checks what
  `AGENTS.md` "Architecture rules" states in prose: dependencies point inward, drivers live only
  in `sql/dialects/`, no module outside that package branches on a dialect
  name, `missingly` is reached only through a bridge, the visualisation facet
  touches no database, and `run()` cannot reach a write. Each rule is handed a
  synthetic violation in the tests before it is trusted — an audit that would
  report zero on a broken tree turns an unchecked assumption into a green
  tick. No baseline, for the same reason as `DOC-02`'s.

### Changed

- **The four cleansing types moved to `dqt.common.models`** — the first thing
  the architecture gate found. `RunStore` reconstructs a stored plan, and
  reaching into `dqt.sql.cleansing` to do it made persistence depend on an
  adapter; the import was deferred inside a function, which is why a
  module-scope reading never showed it. They are domain types anyway: a plan
  is what a reviewer approved, a log entry is what was done. `dqt.sql.cleansing`
  re-exports all four, so **nothing a caller imports has moved.**
- **The documentation gate tolerates nothing (`DOC-02`).** `DOC-01` shipped it
  in ratchet mode against a baseline of 29 pre-existing violations, which was
  the right call while the debt was being paid down. It is paid off: five
  pydantic validators, three constructors and six HTTP endpoints now document
  what they take, return and raise. The baseline file is **deleted** rather
  than emptied — an empty exceptions file is an invitation — and CI runs the
  audit with no `--baseline` flag at all.


## [0.5.0] — 2026-09-06

**Why this is `0.5.0` and not `0.2.0`.** `docs/PROPOSAL-v1.0-roadmap.md` §6
defines a release ladder whose rungs are *gates*, not decorations. Four of
them are now met, in order, and this release is the first tag since `0.1.0`
because the work that closed them landed continuously rather than in four
separable batches:

| rung | gate | closed by |
|---|---|---|
| **v0.2** — safety proven | The four-hash read-only proof against a **live SQL Server** and a live PostgreSQL, not only SQLite | `GATE-02` |
| **v0.3** — the wedge is real | Cleansing round-trips — apply then revert to identical data — for **both** operations, on both servers | `GATE-03`, which found `NEW-U` |
| **v0.4** — a measured budget | A committed benchmark run reporting profiling, rule-evaluation and cleanse-plan timings under published budgets at a stated fixture size | `GATE-04` |
| **v0.5** — every facet decided | No row in the facet table still reads "not started" without an owner decision | `NEW-K`, `VIZ-1`…`VIZ-6` |

`0.2.0`, `0.3.0` and `0.4.0` were **never published**. Their gates were closed
in sequence and are listed above rather than invented as releases that did not
happen.

**The ladder was also reordered.** It originally put PostgreSQL at `v0.2` and
SQL Server at `v0.4` as "the third dialect" — written before the owner named
SQL Server as DQT's primary target. SQL Server now leads every rung, which
makes `v0.2` stronger rather than weaker: it is the engine where
`ReadOnlyEnforcement.ADVISORY` means the server will *not* refuse a write, so
DQT's own guard is the only thing standing between a `read_only` config and a
modified production table.

### ⚠️ Upgrading from `0.1.0`

**Delete your `dqt_runs.db` and let DQT recreate it.** The store's schema
version went from 1 to 3 (`NEW-S`, then `NEW-U`), and DQT refuses a store it
did not write rather than half-reading one — the store is a local artifact
meant to be recreated, not migrated. Nothing else in this release requires
action.


### Deprecated

- **`dqt.sql.cleansing.apply_cleansing`** — superseded by `cleanse_plan()` /
  `cleanse_apply()` / `revert()`. It writes its log to memory and returns it,
  so a caller who drops the return value loses the before-values permanently
  and the change cannot be undone: the defect `DQT-05` exists to fix. It now
  emits a `DeprecationWarning`. See [`docs/API-STABILITY.md`](docs/API-STABILITY.md)
  for the removal schedule.

### Removed

- **`dqt.sql.cleansing.cleanse`** — the pipeline adapter, orphaned when `Q1`
  removed the cleansing stage from `DQTPipeline.run()`. Nothing called it.


### Added

- **Python 3.14 is supported**, and the claim is tied to its evidence: a test
  reads both `pyproject.toml`'s classifiers and the CI matrix and fails if
  either names a version the other does not. A classifier with no CI run is
  an unbacked claim of the most expensive kind — someone installs on that
  version because the metadata said so.
- **The rules screen (`VIZ-6`).** `GET /ui/runs/{id}/rules` lists what each
  rule did, and `GET /ui/rules/{name}` follows one rule across runs. The
  screen exists for the zero: a rule whose scope matches nothing reports no
  failures, which everywhere else reads exactly like a rule that passes, so
  those rules are named **in words above the table** — and only when there
  are any. Failed and errored stay separate columns: a rule that failed found
  a problem, a rule that errored found nothing. History charts oldest-first,
  since the store returns newest-first and plotting it as given would draw
  every improving rule as though it were getting worse.
- **Accessibility is measured, not intended (`VIZ-5`).** `dqt/_theme.py` names
  the palette once and declares which pairs meet on screen; CI computes every
  WCAG 2.1 contrast ratio and fails the build on one that falls short. Doing
  that found two: the conventional amber and teal severity marks measured
  **1.51:1** and **2.81:1** against the page — the amber was barely
  distinguishable from the paper. Both darkened. Structural rules are checked
  on rendered output too: every chart carries `role="img"` and an
  `aria-label`, every table has header cells, there is exactly one `h1` and no
  skipped heading level, and every link is a real focusable `<a href>`.
- **Vazirmatn embedded in Persian pages (`VIZ-4`).** SIL OFL, vendored with
  its licence and inlined as a `data:` URI — never fetched, so a report still
  renders on an air-gapped machine, which is exactly where a DBA opens one.
  Persian without Arabic-script shaping is not slightly off, it is
  unreadable. English pages carry none of it.
- **Persian, and right-to-left layout (`VIZ-4`).** `dqt.i18n` holds a fixed
  English↔Persian glossary — a closed table, proved complete by a test, so a
  missing translation fails CI instead of shipping an English word into a
  Persian page. The screens render in either language, and **identifiers, SQL
  and numbers keep their own direction**: inside an RTL block a browser
  reorders bare Latin text, so `orders.customer_id` would still be present
  but no longer correct. Charts do not mirror — a bar chart is a measurement.
  CLI output and code stay English-only, unchanged.
- **The first three screens (`VIZ-3`).** `GET /ui`, `/ui/runs/{id}` and
  `/ui/runs/{id}/issues` — server-rendered HTML from the same `dqt._html`
  builder and `dqt.viz` charts the report uses, added *beside* the JSON API
  rather than instead of it. No JavaScript: plain pages are keyboard
  accessible and back-button correct by construction. A run that does not
  exist is a 404, because an empty run page reads as a run that went
  perfectly.
- **Set-based dashboard counts.** `RunStore.count_issues_by_severity`,
  `count_issues_by_dimension` and `average_score_by_dimension` group in the
  database — one query each — so a page's cost does not grow with how bad the
  data is. A dimension nothing measured is **absent** rather than zero: the
  screens rely on that distinction to render "not measured" instead of a
  measured failure.
- **The HTML report draws what it reports (`VIZ-2`).** Six dimension
  scorecards — including the five nothing measured, which say "not measured"
  and draw no bar — and an issues-by-dimension chart, both from `dqt.viz`, so
  the static artifact and the pages that come later render the same charts
  from the same code. Every chart's text equivalent is shown on the page, not
  hidden.
- **`dqt.viz` — the chart primitives (`VIZ-1`).** Score bars, bar charts,
  trend lines, severity indicators and scorecards, as inline SVG produced by
  pure functions. No plotting library: a raster image can only be
  smoke-tested, and *"this bar is drawn shorter than that one"* is a claim
  the honesty gate wants a test behind. Every function returns the SVG **and**
  its text equivalent, so the accessibility requirement is structural rather
  than remembered. Severity is carried by a shape and a word as well as a
  colour, and an unmeasured dimension draws no bar at all — "not measured"
  must never look like a full score.
- **The Knowledge/Domain facet (`NEW-K`).** A `REFERENCE` rule expression
  checks that a column's values come from a known set — the validity check
  neither `REGEX` nor `RANGE` can express. The set is either a table in the
  same database, compiled to an anti-join so the planner does the matching,
  or an inline list bound as parameters. An optional `normalize_persian`
  folds Persian and Arabic letter and digit variants on both sides, in SQL.
  DQT deliberately ships no reference *data*: a tool carrying its own
  country list is one stale release away from reporting correct data as
  invalid. This was the last facet in `docs/CONVENTIONS-DQT.md` §2 with no
  module behind it, and a `1.0.0` blocker in `docs/API-STABILITY.md`.
- **An approximate-distinct option for `UNIQUE` rules.** `params:
  {approximate: true}` asks the dialect for an estimate where it has one —
  only SQL Server does. The issue's evidence always carries `approximate`,
  because an estimate and an exact count are different claims.
- **SQL Server exercised against a live server in CI.** `DQT-08` shipped the
  dialect with every assertion made against SQL text; whether `pyodbc` accepts
  the generated ODBC connection string, and whether `INFORMATION_SCHEMA`
  returns what discovery expects, could only be settled against an instance.
  Twelve tests now do, including one asserting that a write on a read-only
  connection **lands** — the limitation `ReadOnlyEnforcement.ADVISORY` encodes,
  now checked rather than only documented.
- **PostgreSQL exercised against a live server in CI**, which verified
  `read_only` enforcement for the first time and immediately found `NEW-M`.

### Changed

- **One stylesheet for the report and the screens.** `VIZ-2` and `VIZ-3` grew
  near-identical CSS in two modules; a severity colour defined twice is one
  that will eventually mean two different things. Alignment and spacing now
  use `start` and `margin-inline-end` rather than `left` and `margin-right`,
  which is what lets a single stylesheet serve both reading directions, and
  the stylesheet has a print mode.
- **Report HTML is built through an escape-by-default builder**
  (`dqt/_html.py`) instead of twenty-odd hand-placed `html.escape` calls.
  Text is escaped, markup is explicit; the one call that would eventually be
  forgotten now cannot be. No new dependency: the plan's Jinja2 proposal was
  reversed because `docs/BACKLOG.md` §4 rules out new hard dependencies and
  the Reports facet must work with no extras installed.
- **The run store records what each rule did (`NEW-S`).** `save_run` was
  dropping `PipelineResult.rules_run` on every run, so the count that says a
  rule matched **zero targets** — the usual way a rule set rots unnoticed —
  was computed and thrown away. There is now a `run_rule_results` table, and
  `load_rule_results` / `load_rule_history` read it back through
  `dqt.ui.api`.
- **Runs record which DQT produced them.** Scores are only comparable within
  a version line; the pipeline stamps the running version onto the result and
  the store keeps it. A result that does not state one is stored as unknown
  rather than guessed at save time.
- **The store's schema version is `PRAGMA user_version`**, replacing a probe
  for one column added by `NEW-A`. A store from an older *or newer* DQT is
  refused by name — reading forwards is no safer than reading backwards.
  **Existing `dqt_runs.db` files must be deleted and recreated**; DQT does not
  migrate this file, by design.
- **Rules on the same table share one scan.** Each check compiles to
  aggregate expressions rather than to a statement, and the checks over a
  table run as a single `SELECT` — what `AGENTS.md` "Performance rules" asks for. Twenty rules
  on one table cost one pass, not twenty. A `REFERENCE` rule pointing at a
  reference table still pays its own scan, because the join it needs changes
  which rows the other aggregates would see. A batch the database rejects is
  retried one check at a time, so a mistake in one rule costs that rule's
  verdict rather than the table's whole report.
- **Cleansing reads are paged by row identity** rather than taken in one
  `fetchall()`, so planning a cleanse of a very large table no longer builds
  a Python list the size of the table. Paged rather than streamed because
  cleansing writes while it reads, and a streaming cursor would have made
  the result depend on the engine's isolation level.
- **Profiling is one aggregate query per table** rather than one per column,
  and `RANGE` and `UNIQUE` rules each cost one query rather than two.
  `_deduplicate` no longer issues a `SELECT *` per duplicate row.

### Fixed

- **`deduplicate` never worked through the supported API (`NEW-U`).** `DQT-05`
  replaced `apply_cleansing` with `cleanse_plan` / `cleanse_apply` /
  `revert` and deprecated the old one — but for `deduplicate` the
  replacement had **three** fatal breaks, on every dialect including SQLite:
  the log could not be stored (the deleted row is a dict, written raw to
  SQLite), apply replayed a deletion as `UPDATE ... SET "None" = ?`, and
  revert did the same against a row that was already gone. Only the
  deprecated path handled it, because it deletes inline and never round-trips
  through storage. `docs/API-STABILITY.md` requires a replacement to be at
  least as capable *before* the old one is deprecated; that deprecation was
  written against an intention. Found by `GATE-03`.
- **`RunStore`'s cleansing log now stores JSON** for `before_value` and
  `after_value` (schema version 3). **Existing `dqt_runs.db` files must be
  recreated.**
- **The HTML report never stated the run's status (`VIZ-0`).** It rendered a
  severity badge reading "info" for a success and "warning" for everything
  else, so `partial` and `failed` were indistinguishable and neither word
  appeared. It now names the status.
- **The HTML report dropped `stage_errors`.** `NEW-B` added them so a run
  could report failure; a degraded run showed an unexplained badge and
  nothing actionable. Failed stages are now listed with what went wrong, and
  a clean run shows no section at all rather than an empty panel.
- **`generate_html_report` raised `FileNotFoundError`** for an output path
  whose directory did not exist, where `RunStore` creates it.
- **`dqt.ui.app`'s docstring told people to bind `0.0.0.0`** — every
  interface, on an app with no authentication, serving schema and table names
  read from a production database. It now binds loopback and says what would
  be exposed.
- **`regex` rules cost two queries**, a bare row count followed by the match.
  The query-budget test never parametrised `regex`, so the pass that removed
  exactly that shape from `RANGE` and `UNIQUE` walked past it.
- **A reference table holding a value twice inflated the denominator.** The
  join matched each data row once per repeat, so "how many values did we
  check" grew and the column looked cleaner than it was — the direction of
  error that hides problems. The join now reads distinct reference values.
- **`NEW-M`** — cleansing addressed rows by SQLite's `rowid`, so every
  cleansing entry point failed on PostgreSQL and SQL Server. Rows are now
  addressed by primary key; deduplication's `MIN(rowid)` ordering became a
  portable `ROW_NUMBER()` window function that also handles composite keys.


## [0.1.0] — 2026-09-05

The v0.1 cut line: everything `docs/PLAN-TDD.md` judged either **silently
wrong** or **false in a shipped docstring**.

Nine units, in the plan's order: `NEW-H` (the CLI dropped the rule files it
was given), `DQT-04` (`regex` rules never evaluated on SQLite), `DOC-01`
(documentation gate — DQT slice; the `MSY` and `PDP` slices remain open, so
the roadmap task itself is not closed), `NEW-C` slice 1 (profiling and
diagnostics grounded), `NEW-A` (`dimension` carried two incompatible
meanings), `DQT-05` (cleansing claimed to be reversible and was not),
`NEW-B` (`run()` could not report failure), `DQT-06` (no exit-code contract,
so the advertised CI gate did not gate), and `DQT-08` (two connection paths,
one of which ignored `read_only`).

Also landed outside that line: the `dqt.sql.dialects` abstraction with a
SQL Server dialect, the semantic classification facet with Iranian
identifiers, the `missingly` bridge, and the read-only HTTP surface's tests.

Suite: 564 tests, 93.70% coverage against a 90% gate.


### Added

- **Classification facet** — `src/dqt/classification.py`, the first code behind
  the facet `docs/CONVENTIONS-DQT.md` §2 had listed as "not started". Pure
  domain logic, no database access, exercised by 132 unit tests.
  - Checksum-**validated**: Iranian national ID (weighted sum modulo 11),
    Iranian Sheba and generic IBAN (ISO 13616 / ISO 7064 MOD 97-10). Expected
    values in the tests are hand-derived from the published algorithms and
    written out as arithmetic in comments.
  - Shape-**recognised** only, and named `is_*` rather than `is_valid_*` to say
    so: Iranian mobile and landline numbers, Shamsi (Jalali) dates, e-mail
    addresses.
  - Persian text normalization (`normalize_persian_text`) as a separate,
    opt-in operation: Persian and Arabic-Indic digits to ASCII, Arabic yeh,
    alef maksura and kaf to their Persian forms, ZWNJ and ZWJ removed. It
    changes values, so it never runs implicitly inside classification.
  - Public API gains `ClassificationResult`, `SemanticType`, `classify_column`,
    `classify_column_name`, `classify_value` and `normalize_persian_text`.
  - **Not** included, deliberately: Shamsi-to-Gregorian conversion (so the
    Esfand leap rule is not applied and 30 Esfand is accepted in every year),
    IBAN per-country length rules, Iranian area-code and mobile-operator
    allocation lists, and any wiring into profiling — `ColumnResult.semantic_type`
    is still `None` in every run. (2026-09-04)
- Documentation gate (`DOC-01`, DQT slice) — `tools/doc_audit.py`, vendored
  verbatim from the Consilient engineering standard, wired into CI as a
  required job running in ratchet mode against `.doc_audit_baseline.json`.
  Pre-existing debt is accepted; any new violation fails the build. `DOC-01`
  itself remains open: the roadmap scopes it to three repositories and only the
  DQT slice is done. (2026-09-04)
- `docs/PROPOSAL-v1.0-roadmap.md` — a critical proposal defining what 1.0.0
  should mean, the defensible product wedge, what to cut, and the hard gates
  that do not exist yet. A proposal for the owner's decision, ranked below the
  authoritative `ROADMAP.md`; nothing in it is settled. (2026-09-04)
- `docs/PLAN-TDD.md` — the 15-unit TDD implementation plan, landed as a
  sequencing document. (2026-08-27)
- `--dry-run` / `--commit` flags on `dqt profile`, with `--dry-run` the default
  (`DQT-03`). (2026-08-19)

### Changed

- **License: Apache-2.0 to BUSL-1.1.** Change Date 2030-09-04, Change License
  Apache 2.0, and an Additional Use Grant limited to internal business
  operations. BUSL-1.1 is source-available, not an OSI-approved open-source
  licence. Versions previously distributed under Apache-2.0 remain available
  under Apache-2.0 — a relicence cannot apply retroactively to published
  releases. (2026-09-04)
- Version set to `0.1.0.dev0`. It had read `0.1.0` since the beginning while
  nothing had ever been released and the project's own v0.1 bar was unmet
  (`NEW-M`). (2026-09-04)
- `docs/PLAN-TDD.md` amended: unit 6 (`DQT-05`) reshaped around the settled Q2
  decision (`cleanse_plan()` / `cleanse_apply()` keyed by `plan_id`, neither
  reachable from `run()`), plus a new SQL Server unit and a new performance and
  scale unit. The document's convention is to annotate in place and never
  delete, so the superseded text remains visible. (2026-09-04)

### Fixed

- `regex` rules now work on SQLite (`DQT-04`). A Python `re`-backed `REGEXP`
  function is registered on every SQLite connection, behind a 256-entry,
  1000-character-limited compiled-pattern cache; a malformed pattern raises
  before any query runs instead of being reported as a data failure. Note the
  scaling limit: the callback is invoked per row, so `regex` rules on SQLite are
  a full scan with per-row Python overhead. (2026-08-27)
- CLI no longer silently drops `rule_files` from a `--config` file, which had
  made `dqt profile --config <file>` run no rule checks at all (`NEW-H`).
  (2026-08-19)
- README no longer claims MIT while the repository shipped a different licence,
  and no longer lists `DQT-04` as an open defect after it was fixed (`DQT-01`).
  (2026-09-04)
- README no longer implies DQT compares runs over time. The metrics store holds
  the data such a comparison would read, but `monitor()` is a pass-through and
  performs no comparison (`NEW-G`). (2026-09-04)
- `ReadOnlyViolationError` gained the `Example` block the documentation standard
  requires. (2026-09-04)
- Phase 0 repository remediation: deleted a legacy pandas package and a broken
  duplicate CI workflow, fixed a CLI that crashed on every invocation, fixed the
  packaging entry point and undeclared dependencies, and rewrote every false
  `[x] DONE` status marker to match verified reality. Three correctness bugs
  were fixed in the process — SQLite rowid/`INTEGER PRIMARY KEY` aliasing that
  silently reported zero changes, NULL-key deduplication that would delete
  distinct rows as duplicates, and non-idempotent `run_metrics` writes that
  duplicated every metric row on re-save. (2026-08-11)

### Security

- All SQL literals are bound as DBAPI parameters and identifier quoting has a
  single authority in `sql/_identifiers.py` (`DQT-02`). The reproduced
  pre-fix exploit — an attacker subquery executing through a range-rule bound —
  is covered by a regression test. (2026-08-19)
- `ConnectionConfig.read_only` is enforced rather than merely accepted
  (`DQT-03`): SQLite connections open with `mode=ro`, and `apply_cleansing()`
  raises `ReadOnlyViolationError` before building any mutating statement.
  Two gaps remain and are tracked: the PostgreSQL path has never been exercised
  because CI has no PostgreSQL service, and `sql/schema_discovery.py`'s
  `connect_sql()` does not consult `read_only` at all (`DQT-08`). (2026-08-19)

### Known limitations

- SQLite and PostgreSQL only. MySQL is a permanent non-goal; SQL Server is
  planned and blocked on a `dqt/sql/dialects/` abstraction.
- Diagnostics cover completeness only.
- `PipelineResult.status` is always `"success"` — there is no per-stage error
  handling, so a failed run raises rather than recording failure (`NEW-B`).
- Cleansing is not persisted and cannot be reverted (`DQT-05`).
- No performance benchmarks exist, so no claim is made about behaviour on
  large tables.

[Unreleased]: https://github.com/alisadeghiaghili/data-quality-toolkit/commits/main
