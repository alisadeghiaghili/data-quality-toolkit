# Getting Started with DQT

> For the person standing DQT up for the first time, against a real database.
> Every command here was run before it was written down. Where something is a
> limitation, it says so rather than leaving you to find out.

DQT points at a live SQL database and computes data-quality statistics **inside
the database**. It does not extract your rows into Python.

You get: profiling statistics, rule violations, quality metrics, a
self-contained HTML report, and an optional read-only web dashboard.

---

## 1. Before you start: the safety rule that matters most

**Connect with a read-only login.** Not because DQT tries to write — profiling
has no code path that mutates — but because `read_only=True` means three
different things:

| Database | What `read_only=True` gives you | Who refuses a write |
|---|---|---|
| SQLite | `mode=ro` on the connection | the driver |
| PostgreSQL | a read-only session | the server |
| **SQL Server** | an ODBC access-mode hint **plus a probe of the login's real write permissions** | the server — when the login holds no write permission; otherwise **nobody** |

On SQL Server the hint is **advisory** — but DQT now *probes* it. On every
`read_only=True` connection it asks the server what the login may actually
write. A login verified as unable to write opens **without a warning** —
silence means the guarantee is real on that connection. A login that can
write gets a `RuntimeWarning` naming the permissions it holds. DQT still
refuses to build a mutating statement itself in either case; the probe is what
tells you whether the server end would *also* stop a write that reached it.

Creating one takes a minute:

```sql
CREATE LOGIN dqt_reader WITH PASSWORD = 'choose-a-strong-one';
CREATE USER dqt_reader FOR LOGIN dqt_reader;
ALTER ROLE db_datareader ADD MEMBER dqt_reader;
GRANT VIEW DEFINITION TO dqt_reader;
```

`db_datareader` covers the data. `VIEW DEFINITION` is what lets DQT discover
tables and columns; without it, discovery returns nothing and DQT reports an
empty database rather than an error.
The same recipe ships as an executable script: `examples/mssql_read_only_login.sql`.

---

## 2. Install

DQT needs **Python 3.11, 3.12, or 3.14** (all three are tested in CI).

```bash
pip install -e .
```

Then add the driver for your database:

```bash
pip install -e ".[sqlserver]"    # SQL Server (also needs an ODBC driver, below)
pip install -e ".[postgres]"     # PostgreSQL
pip install -e ".[ui]"           # the web dashboard
```

SQLite needs nothing extra — it is built into Python.

### SQL Server needs one more thing pip cannot install

`pip install "dqt[sqlserver]"` installs `pyodbc`, which needs a **system ODBC
driver** underneath it. Install Microsoft's **ODBC Driver 18 for SQL Server**
from Microsoft's download page.

Without it, DQT raises an error naming the missing driver rather than failing
obscurely — but it cannot install it for you.

---

## 3. Your first run

### Against SQL Server, with Windows authentication

```bash
dqt profile --dsn "mssql://sqlprod01/SalesDW" --report-dir reports
```

Omitting the username makes DQT emit `Trusted_Connection=yes`, so it connects
as the Windows account running the command.

### Against SQL Server, with a SQL login

```bash
dqt profile --dsn "mssql://dqt_reader:PASSWORD@sqlprod01:1433/SalesDW" --report-dir reports
```

### If the connection fails on the certificate

This is the most likely thing to go wrong on a first run inside a company.

DQT defaults to `Encrypt=yes;TrustServerCertificate=no`, which is the correct
default and which **many internal SQL Servers fail**, because they use a
self-signed certificate. The error mentions a certificate chain.

Two ways past it, in order of preference:

```bash
# Preferred: still encrypted, but do not verify the certificate.
dqt profile --dsn "mssql://sqlprod01/SalesDW?trust_server_certificate=yes"

# Last resort: no encryption at all. Only on a network you trust.
dqt profile --dsn "mssql://sqlprod01/SalesDW?encrypt=no"
```

Only `driver`, `encrypt`, and `trust_server_certificate` are accepted as DSN
options. Anything else is refused rather than forwarded — an ODBC connection
string is semicolon-delimited key/value pairs, so passing arbitrary text into
one would be a connection-string injection.

### Other databases

```bash
dqt profile --dsn "postgresql://user:pass@host:5432/mydb"
dqt profile --dsn "sqlite:///C:/data/mydb.db"
```

---

## 4. What you get back

Per column: **null count, distinct count, minimum, maximum and mean**, plus a
completeness score. A cell reading `n/a` means the statistic was not produced
rather than that it is zero — a text column has no mean, and saying `0` would
be a number DQT never computed.

All six quality dimensions are measured, but two of them need you to say
what you expect.

**Four are answerable from the data alone** — completeness, uniqueness,
consistency and referential integrity. A dimension scores even when nothing is
wrong, so "measured and fine" reads differently from "not measured".

**Validity** needs an expectation, which classification supplies: turn it on
(§5b) and a column recognised as email will report the values that are not
emails.

**Timeliness** reports how old your newest row is without being told anything,
but will not call it *stale* until you say what stale means:

```yaml
timeliness:
  max_age_days: 7
```

Forty days is alarming for an order ledger and unremarkable for an archive.
DQT will not guess which yours is.

**Consistency** is the one people ask about. It does not mean "valid" — it
means *written the same way every time*. A `tier` column holding `gold`,
`Gold` and `GOLD` is one value recorded three ways, and a distinct count
cannot see it because those genuinely are three distinct values. That is
exactly what cleansing's `standardize` operation fixes.

DQT also reads your **foreign keys** and counts orphan rows — rows whose
reference names a parent that does not exist. Those appear under the
`referential_integrity` dimension. A row whose foreign key is NULL is *not* an
orphan: it references nothing, which the null count already tells you.

All of it costs **one query per table**, whatever the column count, so a wide
table is not a slow one.

You get a table of metrics and issues in the terminal, plus a **self-contained
HTML report** — one file, no external assets, safe to email:

```
Report: reports/dqt_report_run-4681e24c.html
```

The report also carries a **Rule Verdicts** section: one row per evaluated
rule with its target counts, its verdict (pass/fail/error), and the
threshold tiers its findings reached (§5, "Two-tier thresholds"). A
zero-target rule — a disabled one, or one whose scope matched nothing —
still gets its row, because a rule that silently vanished from the report is
a rule nobody notices stopping.

Results are also written to a **run store** (`dqt_runs.db` by default, a SQLite
file). That is what gives you history and what the dashboard reads. Keep it
somewhere stable:

```bash
dqt profile --dsn "..." --store C:/dqt/dqt_runs.db --report-dir C:/dqt/reports
```

### A printable PDF (optional)

The HTML report is the one you read; the PDF is the one you print or send to
someone who will never open a terminal.

```bash
pip install "dqt[pdf]"
dqt profile --dsn "..." --pdf
dqt profile --dsn "..." --language fa             # the HTML report, right-to-left
dqt profile --dsn "..." --pdf --language fa       # and the PDF with it
```

It is **behind an extra on purpose**. Every PDF library is heavy, and a lean
install is one of the few things DQT genuinely does better than the
alternatives — so if you do not want a PDF, you do not pay for one. Without
the extra, `--pdf` tells you exactly what to install rather than failing
obscurely.

**Persian renders properly**, not as disconnected letters. The same font the
HTML report embeds is reused, and the text is shaped with HarfBuzz. The PDF
tests read the file back through a PDF parser to prove it, because the failure
that matters here is a document that looks right on screen and turns to
nonsense the moment anyone copies or searches it.

Both reports describe the same columns — that is decided once in the code, so
a statistic added later cannot appear in one and not the other.

### Exit codes

Useful for a scheduled job, and stable across `1.x`:

| Code | Meaning |
|---|---|
| `0` | Nothing gated the run |
| `1` | Error- or critical-severity findings |
| `2` | Warning-severity findings |
| `3` | Configuration or connection problem |
| `4` | Internal error |

`--fail-on` decides **which findings gate the exit code**, and it changes what
you get back. Verified behaviour, on a database with both warnings and errors
present:

| `--fail-on` | Warnings present | Errors present |
|---|---|---|
| `error` *(default)* | `0` | `1` |
| `warning` | `2` | `1` |
| `none` | `0` | `0` |

The row worth noticing is the first one: **with the default settings, warnings
exit `0`.** A scheduled job that only checks "did it exit non-zero" will not
hear about warning-severity findings unless you pass `--fail-on warning`.

A **broken run exits non-zero whatever you set** — `--fail-on none` silences
findings, never failures. That is why `3` and `4` are not in the table above:
no setting suppresses them.

---

## 5. Adding rules

Profiling describes your data. Rules make a **verdict** about it.

Write a YAML file:

```yaml
rules:
  - name: not_null_customer_id
    dimension: completeness
    severity: critical
    scope:
      table_pattern: "customer*"
      column_pattern: "id"
    expression: NOT NULL
    params: {}

  - name: unique_national_id
    dimension: uniqueness
    severity: critical
    scope:
      column_pattern: "national_id"
    expression: UNIQUE
    params: {}

  - name: sane_age
    dimension: validity
    severity: error
    scope:
      column_pattern: "age"
    expression: RANGE
    params:
      min: 0
      max: 130
```

Point a config file at it and pass that to `--config`. There are working
examples in `examples/rules/`.

Twenty-three expressions are available; this section walks through the ones a
first rule file needs. Seven apply to a **column** — `NOT NULL`, `UNIQUE`,
`RANGE`, `REGEX` and `REFERENCE` (values must appear in a reference list or
table), plus `STRING_LENGTH` and `WHITESPACE` (added 2026-12-30, parity
DQT-03):

```yaml
  # Character-length bounds; NULLs are never violations, and the length
  # counts characters on every engine (trailing spaces included).
  - name: sku_length
    dimension: validity
    severity: error
    scope: {table_pattern: products, column_pattern: sku}
    expression: STRING_LENGTH
    params: {min: 8, max: 13}

  # Whitespace hygiene — one closed mode per rule:
  # leading_or_trailing | blank_only | internal_double
  - name: city_has_no_edge_spaces
    dimension: validity
    severity: warning
    scope: {table_pattern: cities, column_pattern: name}
    expression: WHITESPACE
    params: {mode: leading_or_trailing}
```

Three apply to a **table**, and answer questions no column rule can:

```yaml
  # A composite key your schema does not declare.
  - name: order_line_is_unique
    dimension: uniqueness
    severity: critical
    scope: {table_pattern: "order_lines"}
    expression: UNIQUE_TOGETHER
    params: {columns: [order_id, line_no]}

  # Referential integrity for a relationship the database does NOT enforce --
  # which is exactly where orphan rows accumulate.
  - name: customer_must_exist
    dimension: referential_integrity
    severity: error
    scope: {table_pattern: "order_lines"}
    expression: FOREIGN_KEY
    params:
      columns: [customer_id]
      references_table: customers
      references_columns: [id]

  # "When status is shipped, shipped_at must be set."
  - name: shipped_needs_a_date
    dimension: consistency
    severity: error
    scope: {table_pattern: "order_lines"}
    expression: CONDITIONAL_NOT_NULL
    params: {when_column: status, when_equals: shipped, then_column: shipped_at}
```

Omit `column_pattern` for a table rule — it runs once per table, not once per
column.

**No rule takes SQL from you.** Column and table names are quoted and checked
against the table before any query runs; values are bound parameters. That is
deliberate: a rule carrying a raw predicate would be more expressive and would
hand a config file the ability to run arbitrary SQL.

**`REGEX` on SQL Server follows the server, not a version number.** DQT
probes what the server can *do*: one harmless SELECT verifies `REGEXP_LIKE`
in the exact shape the rule compiles to — a matching pair must answer
truthy, a non-matching pair falsy. A server that demonstrates it gets
native regex; a server that does not — measured on SQL Server 2019 and the
CI's 2022 container, error 195 — gets DQT's named *refusal* rather than
zero violations. The answer is cached per DSN per process; a server whose
function answers unexpectedly is refused loudly, never trusted silently.
On SQLite, `REGEX` works but is a per-row Python callback and will not
scale; PostgreSQL evaluates it natively and is the right place for regex
at size.

### Reconciling two tables

The last two expressions compare a table against a **reference table** — the
check a DBA runs by hand after every migration, load, or replica promotion:

```yaml
  # Did the staging load land everything?
  - name: staging_row_count
    dimension: consistency
    severity: critical
    scope: {table_pattern: "staging_orders"}
    expression: ROW_COUNT_MATCH
    params:
      reference_table: orders        # same schema, unless reference_schema says otherwise

  # Does the money still add up?
  - name: amount_sum_matches
    dimension: consistency
    severity: error
    scope: {table_pattern: "staging_orders"}
    expression: AGGREGATE_MATCH
    params:
      reference_table: orders
      column: amount
      aggregate: SUM                 # SUM | AVG | MIN | MAX | COUNT
      tolerance: 0.01                # absolute; or tolerance_percent: 0.5
```

The tolerance is explicit: with neither parameter the comparison is **exact**;
a difference of zero always passes; `tolerance_percent` is relative to the
**reference** value (a zero reference has nothing for a percent to be relative
to, so only an absolute tolerance can save it). An empty table is a verdict,
not an error: two empty tables reconcile to "they agree", and an empty
staging table against a populated source reports the gap — that shape is
exactly why these rules answer even on empty tables.

**Grouped, filtered, and cross-connection** (added 2026-12-30, parity
DQT-09). The pair does three more things. `source_filter` and
`reference_filter` narrow each side through the same closed operator set as
every other filter — zero raw SQL. `group_by` segments the check per group
(per `currency`, say), reporting the total mismatching groups and naming the
worst ten in the evidence. And `reference_connection` names a secondary
connection, so the reference side can live in a **second database**:

```yaml
  - name: replica_sum_per_currency
    dimension: consistency
    severity: error
    scope: {table_pattern: "orders"}
    expression: AGGREGATE_MATCH
    group_by: [currency]
    params:
      reference_table: orders
      reference_connection: warehouse-replica  # a reference_connections entry
      column: amount
      aggregate: SUM
      tolerance: 0.01
```

Every `reference_connections` entry is opened **read-only** — one that says
`read_only: false` is refused at config load, because DQT opens it itself.
Each side is one read-only aggregate query, compared in Python on `Decimal`
(a financial sum never drifts through float), and the group set is capped at
10 000 distinct groups — a side with more is refused loudly rather than
materialised. The plain scalar same-connection case is untouched: still the
one CROSS JOIN.

**Use `consistency` as the dimension.** The closed set is completeness,
validity, uniqueness, consistency, referential_integrity and timeliness —
there is no `accuracy` dimension (`00-START-HERE` said so until 2026-12-13;
it was the stale side). A rule whose dimension is outside the closed set is
now **refused at load time** (BACKLOG NEW-Q, fixed 2026-12-15): `dqt check`
exits 3 naming the file and the offending value, and a `profile` run
continues without those rules, reporting the refusal as a stage error.
Spelling is exact — `Completeness` with a capital letter is as invalid as
`accuracy`.

### Volume, freshness, schema and coverage verdicts

Three more table-level expressions answer the questions a DBA asks after the
migration, not about the data itself:

```yaml
  # Is data still arriving?
  - name: events_are_fresh
    dimension: timeliness
    severity: error
    scope: {table_pattern: "events"}
    expression: FRESHNESS
    params:
      column: occurred_at
      max_age: 24
      unit: hour            # minute | hour | day

  # Did the load land a plausible number of rows?
  - name: people_volume
    dimension: completeness
    severity: critical
    scope: {table_pattern: "staging_people"}
    expression: ROW_COUNT
    params: {min: 1}        # and/or max; a bound left out is not checked

  # Did the migration keep the shape?
  - name: staging_schema_intact
    dimension: consistency
    severity: error
    scope: {table_pattern: "staging_orders"}
    expression: SCHEMA_MATCH
    params: {reference_table: orders}
```

`FRESHNESS` compares the newest value of a timestamp column against
`max_age` + `unit`. A naive timestamp is read as **UTC** (DQT's reference
frame — every clock in the package is UTC); on SQLite, dates are ISO-8601
text. An empty table is a finding ("no timestamp values — data is not
arriving"), not a crash, and a column whose type the dialect refuses MAX
over is an error issue, not a silent pass.

`ROW_COUNT` is an absolute range, not a comparison against another table —
that is `ROW_COUNT_MATCH`'s job. With neither bound the rule is refused: a
range that checks nothing is a false clean bill.

`SCHEMA_MATCH` compares the two tables' **discovered column metadata** —
no query runs at all. Three difference classes are reported together:
columns missing from the target, extra columns in the target, and type
mismatches. v1 compares the leading type token, so `VARCHAR(50)` matches
`VARCHAR(100)` — lengths differ between environments without meaning a
different column.

`DATE_GAP` (added 2026-12-15, parity 1.3b) answers a coverage question the
aggregate checks cannot: **are business days missing between the first and
last date a column holds?** A gap is a *missing business day* inside the
inclusive span `[MIN(column), MAX(column)]` — not a calendar gap, so a
table that lands only on business days does not report weekend noise.

```yaml
  - name: daily_coverage
    dimension: timeliness
    severity: error
    scope: {table_pattern: "daily_events"}
    expression: DATE_GAP
    params: {column: day, exclude_weekends: true, exclude_dates: ["2026-05-12"]}
```

- `column` (required, exactly one): the date column the walk covers.
- `exclude_weekends` (optional bool): Saturday and Sunday leave the
  business-day count.
- `exclude_dates` (optional list): named holidays — strict ISO-8601
  `YYYY-MM-DD` with ASCII digits (a Persian-digit date is refused by name;
  the machine format is the machine format), bounded at 366 entries, and
  entries outside the span are ignored.

The verdict carries the exact `missing_business_days` count, the span, the
present and excluded day counts, and a bounded preview of the earliest
missing days (`missing_preview`: ten entries, "+N more" past that — the
standing rule that evidence never materialises the whole set). Percent
thresholds have a real denominator here — the business days in the span —
unlike the table-level count checks that refuse them for having none. An
empty table or an all-NULL column is a finding ("no date values — coverage
cannot be judged"), not a crash; a value that is not a date is an error
issue naming it. The walk is bounded: a span beyond 36,600 days (a hundred
years) is refused by name rather than ground through.

The type gate is per engine, asked of the dialect: PostgreSQL and SQL
Server walk true `date` columns only — a `timestamp` is a named refusal,
not a silent truncation. SQLite has no true date type, so its gate is the
FRESHNESS one (orderable types) and ISO text is parsed; a timestamp-shaped
literal's day is its calendar day as stored, never timezone-shifted.

### Threshold tiers: warn, fail — and when it matters, critical

A rule fires on its first violation by default. On a ten-million-row table,
three NULLs and thirty thousand are both "violations" — but they are not
the same emergency. `thresholds` tiers a count-based rule's verdict:

```yaml
  - name: order_email_complete
    dimension: completeness
    severity: error            # the FAIL tier's severity
    scope: {table_pattern: orders, column_pattern: email}
    expression: NOT NULL
    params: {}
    thresholds:
      warn_at: 1               # 1+ NULL  -> issue at "warning"
      fail_at: 100             # 100+     -> issue at "error" (severity)
      critical_at: 5000        # 5000+    -> issue at "critical" (optional)
```

The semantics, exactly: **zero violations always pass**; bounds are
**inclusive**; reaching the fail bound reports at the rule's `severity`;
reaching the critical bound (optional, since parity DQT-03) reports at
`"critical"`; reaching only the warn bound reports at `"warning"`;
reaching no bound reports nothing. The rungs ascend — warn ≤ fail ≤
critical wherever the kinds agree — and an inverted ladder is a config
error. Percent bounds (`*_percent_at`) are of the population the check
evaluates — total rows, or the non-NULL checked count for `REFERENCE`. A
`--fail-on error` CI gate ignores the warn tier and fails only on the fail
tier: that split is the whole point.

The ladder applies to the fifteen count-based expressions (`NOT NULL`,
`UNIQUE`, `RANGE`, `REGEX`, `REFERENCE`, `STRING_LENGTH`, `WHITESPACE`,
`MONOTONIC`, `COLUMN_ORDER`, `TEMPORAL_WINDOW`, `PARENT_COVERAGE`,
`UNIQUE_TOGETHER`, `FOREIGN_KEY`, `CONDITIONAL_NOT_NULL`, `DATE_GAP`) —
percent bounds are refused for the three table-level expressions whose
aggregates compute no row count (`DATE_GAP` excepted: its denominator is
the business days in the span). The rest have their own knob
(`FRESHNESS`: `max_age`; `ROW_COUNT`: `min`/`max`; reconciliation:
`tolerance`), and a `thresholds` block on them is refused by name rather
than ignored. A malformed ladder — empty, two bounds on one tier, inverted
— is a config error (exit 3), not a runtime surprise.

To switch a rule off entirely during a migration, set `enabled: false`.
The rule is skipped before any scan, and the run summary still names it
with zero targets — the decision stays visible.

### Filtering the rows a rule sees

Some tables carry rows that were never meant to satisfy the rule: soft-
deleted records, test data, closed accounts. `filter` narrows a rule to the
rows it should judge:

```yaml
  - name: active_order_email
    dimension: completeness
    severity: error
    scope: {table_pattern: orders, column_pattern: email}
    expression: NOT NULL
    params: {}
    filter: {column: status, op: equals, value: active}
```

The operators are a closed set — `equals`, `not_equals`, `is_null`,
`is_not_null`, `greater_than`, `greater_or_equal`, `less_than`,
`less_or_equal` — because a rule file narrows rows; it does not write SQL.
The value is bound, and the column's own affinity governs the comparison.

Under the hood the rule's aggregates run inside a filtered derived table,
so a filtered rule pays for its own scan (the reconciliation and REFERENCE
precedent) — and two rules sharing the same filter share that scan. An
empty subset is a verdict, not an error: a filter matching no rows makes
every count zero, and zero violations pass. Percent thresholds are of the
**filtered** population — "warn at 1%" for a rule that only sees active
rows means 1% of active rows.

The filterable set is the six column-level count-based expressions
(`NOT NULL`, `UNIQUE`, `RANGE`, `REGEX`, `STRING_LENGTH`, `WHITESPACE`)
plus the table-scoped `COLUMN_ORDER` (filtering changes the population,
not the comparison); `MONOTONIC` is refused, because filtering changes
the sequence it judges.
The table-level expressions and `REFERENCE` are refused by name — their
shapes need per-fragment filter integration — rather than silently
ignoring the key.

### Show me the rows that failed

A count says "seven emails are NULL"; the next question is always "which
seven?". Opt a rule in with `sample_rows`:

```yaml
  - name: email_completeness
    dimension: completeness
    severity: error
    scope: {table_pattern: people, column_pattern: email}
    expression: NOT NULL
    params: {sample_rows: true}
```

When the check fails, the engine runs one more bounded read —
`SELECT * … WHERE <the violation> LIMIT 5`, through the dialect's own
limit syntax — and attaches the rows to the issue's evidence. They flow
into the run store, the JSON export (`--json-out`), the HTML report's
issues section and the PDF report's sample blocks without anything else
knowing about them.

Three things to know. **Opt-in, per rule**: without the flag the evidence
is exactly what it was — evidence growth is the rule author's decision, not
a default. **Bounded**: five rows, an arbitrary page (no ordering is
claimed), and a rule with seven violations samples five — which five is not
promised. **Matching**: the sample predicate mirrors the aggregate's — a
filtered rule samples from its subset, and RANGE's samples exclude NULLs
because its count does.

Nine expressions are covered: the six whose violating rows are a single
portable WHERE clause (`NOT NULL`, `RANGE`, `CONDITIONAL_NOT_NULL`,
`STRING_LENGTH`, `WHITESPACE`, `COLUMN_ORDER`), and the three that needed
an extraction shape of their own (`UNIQUE`, `REFERENCE`, `REGEX`, added
2026-12-14, parity 1.6c). UNIQUE's sample is a
window over the duplicate groups keeping rank > 1 — exactly the count's
"extra" rows, one arbitrary member of each group staying behind.
REFERENCE samples through the violation condition the fragment was built
with, so sample and count cannot drift. REGEX samples through the
dialect's own match predicate — the same function the aggregate's CASE
wraps, asked twice with the same inputs. The table-level expressions are
refused by name: their verdicts are about a table, not rows. A failing
sample read fails the check like any other query — a diagnostic extra is
not a silent second
verdict.

### Count coded-missing values as violations

NULL is not the only missing value a real table carries. `""`, `"N/A"`,
`"نامشخص"`, `-99` — codes that mean "unknown" without being NULL. A
`NOT NULL` rule names them with `params.sentinels`:

```yaml
  - name: status_completeness
    dimension: completeness
    severity: error
    scope: {table_pattern: customers, column_pattern: status}
    expression: NOT NULL
    params:
      sentinels: ["", "N/A", "نامشخص"]
      sample_rows: true
```

Up to 64 values, uniform — all strings, or all finite numbers. Booleans,
`None`, NaN, infinity, empty and mixed lists are refused loudly by name:
a long code list is a reference set, and belongs in a lookup table behind
`REFERENCE`. The values are bound parameters, never SQL text — an
injection-looking sentinel counts its row and breaks nothing. One shared
predicate drives the count, the bounded sample and the quarantine move,
so the counted, sampled and moved sets are the same rows. A `NOT NULL`
rule without the key compiles to exactly the SQL it always did.

### Check each group separately

A single count can hide a problem confined to one group — or spread across
all of them. `group_by` segments a count-based rule: the violation count is
evaluated per group, in one `GROUP BY` pass.

```yaml
  - name: email_completeness_by_branch
    dimension: completeness
    severity: error
    scope: {table_pattern: employees, column_pattern: email}
    expression: NOT NULL
    group_by: [branch_id]
```

The finding reports the total number of failing groups and names the worst
ten in `evidence["failing_groups"]` — each with its group values, its row
count and its violation count. The group set is never materialised on the
client: a summary statement answers the totals in one row and a bounded
fetch names the worst pages, so the cost is constant in group cardinality —
never one query per group.

Three bounds. **At most four columns** — a wider `GROUP BY` is a different
query per rule, not a segmentation. **Count-based expressions only** —
`NOT NULL`, `UNIQUE`, `RANGE`, `REGEX`, `CONDITIONAL_NOT_NULL`,
`COLUMN_ORDER`, `ROW_COUNT`, `STRING_LENGTH`, `WHITESPACE`; anything else
is refused by name. `FRESHNESS` is excluded on purpose: its verdict compares
each group's newest timestamp against *now* in Python, so an exact grouped
total would need every group's newest value on the client — the unbounded
group set this feature forbids. **No `sample_rows` with it** — the evidence
is the failing groups themselves; a row sample within a group is not yet
defined, and the combination is refused rather than silently ignored.

### Let DQT draft the first pass

Writing rules for a schema you have never seen is the slowest part of
adopting any of this. `dqt suggest-rules` reads what a profile measured
and proposes the rules that would keep it measured:

```bash
dqt suggest-rules --dsn "sqlite:///warehouse.db" --output suggested-rules.json
```

The suggestions, per column:

| The profile shows | DQT suggests |
|---|---|
| No NULLs today | `NOT NULL` — retain it |
| Every value distinct | `UNIQUE` — it is a key |
| A handful of distinct strings (≤ 20) | `REFERENCE` with those values inline |
| Numeric, with observed bounds | `RANGE` with the bounds the data itself supplies |

Two things to know before you trust the file. **It is a proposal, not a
verdict**: every suggestion carries `severity: warning`, nothing is
applied, and the file is only useful once you have read it — escalate what
you accept, delete what you do not. And **the enum suggestions are string
enums only**: a numeric column's "enum" would be compared through a
coercion that works on SQLite (verified) but is unverified on PostgreSQL
and SQL Server, so those columns are skipped rather than guessed at. The
output loads through the same `load_rules` path as any rule file, so what
you review is exactly what would run.

**From a run store, or in YAML.** `--from-store` derives the same candidates
from the most recent run's stored statistics instead of profiling live — the
store holds measurements, not values, so it proposes `NOT NULL` / `UNIQUE` /
`RANGE` but never `REFERENCE`; for enum suggestions, profile live.
`--format yaml` (or an `.yaml` / `.yml` output path) writes the review file
in the format rule files are written in: rule order is preserved and Persian
values are never escaped. Either way the output loads through the same
`load_rules` path.

```bash
dqt suggest-rules --from-store --store dqt_runs.db --output suggested-rules.yaml
```

---

## 5b. Naming what a column holds (optional)

DQT can infer each column's **semantic type** — email, IBAN/Sheba, Iranian
national ID, mobile or landline number, Shamsi date — and show it in the
report beside the database type.

**It is off by default, and the reason is what it reads.** Every other stage
computes inside the database and brings back numbers. A checksum cannot work
that way: recognising a national ID means seeing the ten digits. So this is
the one stage that pulls real values into your Python process — and the
validators are most useful exactly where the values are the ones you would
least want copied. Turning it on should be your decision.

Enable it in the config file:

```yaml
connection_id: sales
classification:
  enabled: true
  sample_size: 500          # rows read per table; the read is always bounded
  persian_normalization: true   # fold Persian/Arabic digits before matching
```

When enabled it costs **one bounded query per table** — not one per column,
and never an unbounded read.

A column that was examined and matched nothing reads `unknown`. A column that
was never examined reads `n/a`. Those are different answers and the report
keeps them apart.

## 6. The dashboard

The web UI is **read-only and has no authentication.**

```bash
pip install -e ".[ui]"
dqt serve --store C:\dqt\dqt_runs.db
```

Then open <http://127.0.0.1:8000/ui>. Use `--port` for a different port.

### What the screens show

- **Overview** — the most recent run, quality by dimension, recent runs.
- **Run** — that run's dimension scores, **what got worse since the previous
  run**, issue counts, and its tables.
- **Columns** — every profiled column with its type, semantic type, nulls,
  distinct count, minimum, maximum, mean and completeness. This is the screen
  to open when you want to know what is actually in a table.
- **Issues** and **Rules**, with a pass-rate trend per rule.

The "changed since the previous run" panel only appears when there *is* a
previous run. An empty panel would read as "nothing changed", which is a
different claim from "there was nothing to compare against".

### DQT refuses to publish itself, and you should know why

`dqt serve` binds `127.0.0.1` — reachable only from the machine it runs on —
and **refuses any other address** unless you say explicitly that something
authenticates in front of it:

```
$ dqt serve --host 0.0.0.0
Configuration error: Refusing to bind '0.0.0.0': the dashboard has no
authentication, and that address is reachable from other machines...
```

That is not caution for its own sake. What these pages return is schema names,
table names, column names, and a ranked list of exactly where your data is
weakest. Read-only does not mean harmless — that is a map of a production
schema and its soft spots, served without a login to anyone who can open the
port.

If a reverse proxy or tunnel already authenticates in front of DQT, say so:

```bash
dqt serve --host 0.0.0.0 --allow-unauthenticated-remote-access
```

### What the dashboard cannot do

**It cannot start a scan.** Every route is a `GET`; there is no run button.
The dashboard shows runs that already happened.

That is not a problem in practice, and the answer is the next section.

---

## 5c. Which columns go missing together (optional)

Completeness tells you *how much* is missing. This tells you *what is missing
with what*:

```yaml
missingness:
  enabled: true
  top_patterns: 5
```

```
2 columns are missing together in 'leads': email, phone are all NULL in 3 row(s).
2 columns are missing together in 'leads': company, source are all NULL in 2 row(s).
```

Three columns each 20% NULL might be one upstream feed dropping all three from
the same fifth of your rows, or three unrelated gaps. **The null counts are
identical either way** — only the pattern distinguishes them, and the first is
one bug while the second is three.

Off by default because it costs a second scan of each table, on top of the one
profiling already makes.

Rows missing *nothing* are not reported, and neither is a single column on its
own — that is just the null count again.

**This counts; it does not explain.** Whether the missingness is random is a
statistical question, and `missingly` answers it through DQT's bridge. DQT
reports the pattern; missingly explains it.

## 6a. Watching quality change over time

Every metric records how far it moved since the previous run against the same
store. That happens automatically — it is what the store is for.

DQT will not call a change a *problem* until you say how far is too far:

```yaml
monitoring:
  max_score_drop: 0.1     # a dimension score may fall 10 points between runs
```

Then a bigger fall is reported:

```
WARNING  people  email  completeness
  Drift: completeness on 'people.email' fell 0.750 since the previous run,
  past the 0.1 tolerance (1.000 -> 0.250).
```

Three things worth knowing:

- **An improvement is never reported.** A tolerance on the size of the change
  would alert you whenever your data got cleaner.
- **A first run cannot drift.** There is nothing to have drifted from, and a
  metric seen for the first time is recorded as having no drift rather than
  zero drift.
- **Tables drift too, not just columns.** A table's score is the mean of its
  columns, so a table-wide decline shows up even when no single column crossed
  the line.

A score that swings ten points a day is alarming on a customer table and normal
on a staging table that is truncated and reloaded. DQT will not guess which
yours is.

## 6b. `dqt check` — rules only, for CI

`dqt profile` computes statistics and writes a report. When all you want is a
gate, `dqt check` evaluates the rules and nothing else:

```bash
dqt check --dsn "mssql://sqlprod01/SalesDW" --rules rules.yaml --fail-on warning
```

It is genuinely cheaper: rules need the table list, not the profile, so no
column statistics are computed. Same exit codes as `profile`.

**Running it with no rules exits `3`, not `0`.** A gate that checks nothing
must not report success — that failure would be silent, in CI, exactly where
nobody is watching.

### Machine-readable output

Both `dqt check` and `dqt profile` accept `--json-out PATH`: the whole run —
identity, status, timing, stage errors, metrics, issues and the per-rule
summaries — as one JSON document, for CI to consume, a dashboard to load, or
two runs to be diffed (keys are sorted and the document indented, so the
diff is readable):

```bash
dqt check --dsn "..." --rules rules.yaml --json-out run-results.json
```

The exit codes are the same contract they always were — the export is an
additional artifact, not a changed gate.

## 6c. Alerts — paging when a run breaks

The exit code is for CI. A scheduled job has nobody watching it, so the config
file can carry an `actions` section: each action is a webhook (Slack and Teams
incoming webhooks both work) with a trigger condition.

```json
{
  "connection_id": "prod",
  "actions": [
    {
      "name": "dba-page",
      "url": "https://hooks.slack.com/services/T00/B00/XXXX",
      "on": "on_critical_failure"
    }
  ]
}
```

The conditions form a ladder over the run's two facts — its status and its
issues' severities:

| `on` | Fires when |
|---|---|
| `all` | always |
| `on_failure` | the run itself did not complete cleanly (`failed` or `partial`) |
| `on_critical_failure` | `on_failure`, or any issue of severity `error`/`critical` |
| `warning` | `on_critical_failure`, or any issue of severity `warning` |

Note what `on_failure` does **not** react to: rule findings on a run whose
stages all completed. "The machine broke" and "the data is dirty" are two
different pages — use the severity rungs for the latter.

The payload is JSON: run identity, status, counts by severity, up to ten
issues (bounded, the same rule as database evidence), stage errors, and a
`text` one-liner that Slack and Teams render natively. **Treat the webhook URL
as a credential** — DQT never logs it whole; a delivery failure is reported on
stderr with the URL masked, and the exit code is unchanged: a webhook that
stopped answering is an operations problem, not a data-quality finding.

`dqt check` reads the same `actions` section from its config file.

What this does not do (yet): cross-run suppression or grouping (a scheduled
job is a fresh process each time, and honest suppression needs durable state),
email, retries.

## 7. Giving it to someone who does not use Python

This is the normal deployment, and it works today:

1. **You** schedule `dqt profile` — Windows Task Scheduler or cron.
2. **You** run the dashboard as a service, bound to loopback on their machine
   or behind an authenticating proxy.
3. **They** open the dashboard and read it. They never touch Python.

A Task Scheduler action for a nightly scan:

```
Program:   C:\Python313\Scripts\dqt.exe
Arguments: profile --dsn "mssql://sqlprod01/SalesDW" --store C:\dqt\dqt_runs.db --report-dir C:\dqt\reports --fail-on warning
Start in:  C:\dqt
```

Every morning the dashboard has fresh numbers, and the rule-history page shows
each rule's pass rate over time.

Run the dashboard the same way — as a service, on their machine:

```
Program:   C:\Python313\Scripts\dqt.exe
Arguments: serve --store C:\dqt\dqt_runs.db
```

---

## 8. Cleansing — read this before you use it

Cleansing is the one part of DQT that **writes**. It is never reached by
`dqt profile`; you have to call it deliberately from Python.

It is a three-step cycle, and the split is the safety feature:

```python
from dqt.sql.cleansing import cleanse_plan, cleanse_apply, revert

plan = cleanse_plan(config, configs, store=store)   # reads only, writes nothing
cleanse_apply(plan.plan_id, config, store=store)    # executes the reviewed plan
revert(plan.plan_id, config, store=store)           # puts it back
```

`cleanse_plan` works against a **read-only connection** — producing a plan from
production needs no write authority. Only `cleanse_apply` writes, and it
refuses to run if:

- the plan is unknown, or was already applied (a plan is a one-shot
  authorisation), or
- the connection is read-only, or
- **the data changed since the plan was computed.** Applying a stale plan would
  record before-values that no longer describe what is there, so the undo built
  on it would corrupt rather than restore.

`revert()` makes the symmetric check on the other side of the cycle. Before
writing anything it verifies that every row the plan touched still holds the
value the plan wrote — and that a row the plan deleted is still absent. If
someone edited the data after `cleanse_apply`, the revert refuses with a
`CleansingError` naming the changed rows, instead of overwriting those later
edits with the plan's before-values. Held by
`tests/unit/sql/test_revert_stale_check.py` (NEW-N).

The older `apply_cleansing()` is deprecated. It returns its audit log instead
of persisting it, so dropping the return value loses the before-values
permanently. Use the three-step cycle.

### Quarantine — move invalid rows instead of deleting them

The fourth operation (added 2026-12-14) is the middle path for "what do I do
with the invalid rows?": instead of deleting them, **move** them to a
quarantine table you own, each carrying its reason — reversibly, through the
same plan/apply/revert cycle:

```python
from dqt.sql.cleansing import CleansingConfig, quarantine_ddl, cleanse_plan

config = CleansingConfig(
    table_name="orders",
    column_name=None,
    operation="quarantine",
    params={
        "rule": {"expression": "NOT NULL", "column": "email"},
        "reason": "email must be present",   # required: evidence, not mystery
    },
)
```

Three things to know:

- **DQT performs no DDL.** You create the destination — `quarantine_ddl()`
  generates the exact statements (the engine's type-exact copy of the source
  plus the three evidence columns: `dqt_quarantine_reason`,
  `dqt_quarantined_at`, `dqt_plan_id`). Plan-time validation checks the
  destination exists and carries the right columns, and a missing one fails
  with the generated DDL in the error — one paste from fixed.
- **The move is atomic** (INSERT + DELETE in the apply transaction), and
  `revert()` puts every row back — NULLs included — and empties the
  destination. The log is the source of truth, so a revert works even if the
  destination was altered since.
- **Nine expressions are covered**: `NOT NULL`, `RANGE` and
  `CONDITIONAL_NOT_NULL` (1.7a — violating rows are a single portable
  WHERE clause), plus `UNIQUE`, `REFERENCE` and `REGEX` (1.7b, same day),
  plus `STRING_LENGTH`, `WHITESPACE` and `COLUMN_ORDER` (parity DQT-03/05
  — through the rule engine's own shared predicates, so the moved set is
  the counted set by construction, as with `REFERENCE`).
  UNIQUE moves **every member of a duplicate group** — keeping "the first"
  would be an arbitrary, non-reproducible choice about which row survives
  a destructive operation. REFERENCE moves through the rule fragment's own
  violation condition, so the moved set is the counted set *by
  construction* (a NULL in the reference side cannot make the predicate
  UNKNOWN). REGEX moves through the dialect's own match predicate — on a
  dialect with no regex support the plan fails by name, as the rule
  engine refuses. The table-level expressions stay out: their verdicts are
  about a table, not rows. The target table needs a primary key (the
  destination copy carries columns, not a physical locator).

The timestamp on a quarantined row is an ISO-8601 *string* on every engine
(it sorts, it is unambiguous across engines, and it binds without a
driver-specific datetime adapter); the plan's `applied_at` in the store stays
the authoritative moment.

---

## 9. Troubleshooting

**`No module named uvicorn`** — the dashboard needs its extra:
`pip install -e ".[ui]"`.

**A certificate error on SQL Server** — see §3.

**Discovery finds no tables** — the login is missing `VIEW DEFINITION`. See §1.

**A `RuntimeWarning` about read-only being advisory on SQL Server** — that is
DQT telling you the truth from §1, not a bug: the probe found your login holds
write permissions, and the warning names them. Create the read-only login from
§1 (or run `examples/mssql_read_only_login.sql`) and connect with it — a
verified login is not warned at.

**Telling a DQT failure from a bug in your script** — every error DQT raises
for a condition of its own descends from `DQTError`:

```python
from dqt import DQTError, ConfigurationError, ReadOnlyViolationError

try:
    pipeline.run()
except ConfigurationError:
    ...   # the run never happened; fix the config
except DQTError:
    ...   # DQT failed; alert
```

Each type also inherits the built-in it replaced, so `except ValueError`
around older code keeps working.

**`import dqt` picks up the wrong copy** — if you have DQT checked out in more
than one place, an old editable install can shadow the one you are working in.
Check with:

```bash
python -c "import dqt; print(dqt.__file__, dqt.__version__)"
```

---

## 10. What DQT does not do

Permanent non-goals, not gaps: service or performance monitoring (latency, CPU,
wait stats), data masking, compliance tooling, and MDM / golden-record.

For where DQT stands against its own capability floor, see
[`dqt_competitors.md`](dqt_competitors.md) §1.
