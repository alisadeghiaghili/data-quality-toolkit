# DQT — Backlog Supplement

> **This is not the task list.** The authoritative task spec for DQT is
> `ROADMAP.md` in the **Aghili Data Ecosystem engineering standard**
> (`aghili-engineering-standards`), which defines task IDs `DQT-01` … `DQT-09`,
> their dependencies, locked decisions, and per-task acceptance criteria — plus
> the cross-repo `ALL-01`, `DOC-01` … `DOC-04`, and `ARC-01`.
>
> Work from those IDs. This file exists only to record **defects found since
> that roadmap was written that do not yet have an ID**, and to track which
> roadmap tasks have landed *where*.
>
> If an item here ever conflicts with the roadmap, the roadmap wins
> (`00-START-HERE.md` §1).

**Verified:** 2026-08-22 against `origin/main` at `915bb1c`.

---

## 1. Roadmap task status — and a landing problem

This section previously claimed both `DQT-02` and `DQT-03` were complete at
commits `a1f6ce7` and `7ae3fdc` respectively, exported as patches from an
environment with no push credentials. Neither commit exists in this
repository (`git cat-file -t a1f6ce7` and `git cat-file -t 7ae3fdc` both
fail) — that record could not be reproduced and should not have been trusted.

`DQT-02` has since actually been implemented, from scratch, in this
repository:

| Task | Branch | Result | On `main`? |
|---|---|---|---|
| `DQT-02` — parameterize SQL, unify identifier quoting | `dqt-02` | 158 → 166 passing; `range` bounds bound as DBAPI params; `_qualified_table` deleted; `sql/_identifiers.py` the sole quoting authority; the exact `DQT-critical-review.md` §1.3 payload plus a malicious-table-name payload blocked in `tests/unit/sql/test_sql_injection.py`, with a revert → fail → restore → pass transcript | **Yes** (merged via PR #3, `e72d93d`) |
| `DQT-03` — enforce `read_only`, add `--dry-run` | `dqt-03` | 166 → 183 passing; `sql/rules.py::_get_connection` opens SQLite `mode=ro` (PostgreSQL: `SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY`, untested — no driver in CI); `sql/cleansing.py::apply_cleansing` raises `ReadOnlyViolationError` (new: `src/dqt/exceptions.py`) before building any mutating statement when `read_only=True`, and separately defaults to `dry_run=True`; `dqt profile` gained `--dry-run`/`--commit`; four-hash checksum proof and a revert → fail → restore → pass transcript in `tests/unit/sql/test_read_only.py` | **Yes** (merged via PR #4, `1b3f917`) |
| `DQT-04` — register a SQLite `REGEXP` function | `dqt-04` | 185 → 190 passing; `sql/rules.py::_get_connection` registers a Python `re`-backed `REGEXP` function on every SQLite connection it opens, behind a bounded (256-entry), length-limited (1000 char) compiled-pattern cache; `_eval_regex` now raises `ValueError` for a malformed pattern before any query runs instead of reporting a false data failure; fail → pass transcript (`sqlite3.OperationalError: no such function: REGEXP` → passing) in `tests/unit/sql/test_rules.py` | **No** (PR open, not merged) |

**Consequence:** `main` (at `915bb1c`) now has both `DQT-02`'s fix (PR #3,
`e72d93d`) and `DQT-03`'s fix (PR #4, `1b3f917`) merged. `read_only`
enforcement is real on `main`: `sql/rules.py::_get_connection` opens SQLite
`mode=ro`, and `sql/cleansing.py::apply_cleansing` raises
`ReadOnlyViolationError` before building any mutating statement when
`read_only=True` (`git grep -n read_only -- src/` and
`git grep -n ReadOnlyViolationError -- src/ tests/` both show it wired
through; see `tests/unit/sql/test_read_only.py`). The full suite passes: 185
tests (`pytest -q`).

**Action:** none — both fixes are merged. The one gap that remains is the
PostgreSQL side of the same enforcement (`SET SESSION CHARACTERISTICS AS
TRANSACTION READ ONLY`): it is still untested, since there is no PostgreSQL
driver or server available in CI.

`DQT-04` (SQLite `REGEXP` registration) was implemented on branch `dqt-04` and
is merged: PR #7, merge commit `c80eb63`. See the update below.

> **Superseded.** The list that followed this paragraph named `DQT-01`,
> `DQT-05`, `DQT-06`, `DQT-08`, `DQT-09`, `DOC-01`/`DOC-02` and `ARC-01` as
> unstarted. Every one of them has since landed; the project is at 1.8.0 and
> `CHANGELOG.md` records each. This paragraph is kept only so the roadmap's own
> history stays readable — **do not act on it.** Check `CHANGELOG.md` and the
> source tree for what is actually open.

Remaining roadmap tasks as of that check, since superseded:
`DQT-01` (README status block), `DQT-05` (persist cleansing log, implement
`revert`), `DQT-06` (exit-code contract), `DQT-08`
(two-PostgreSQL-driver split), `DQT-09` (exception hierarchy),
`DOC-01`/`DOC-02` (documentation gate and debt), `ARC-01` (architecture gate).

### Update 2026-09-04 — `DQT-04` merged, `DOC-01` partially landed

`DQT-04` is merged: PR #7, merge commit `c80eb63`. `main` now carries the
SQLite `REGEXP` registration; the README bullet that called it an open defect
was removed on branch `dqt-01`.

**`DOC-01` — the DQT slice landed on branch `doc-01`; the task is NOT closed.**
The roadmap scopes `DOC-01` to three repositories (`MSY`, `DQT`, `PDP`) and its
acceptance criteria require the gate wired into CI in **all three**. Only the
`DQT` slice is done. The `MSY` and `PDP` slices remain outstanding and
`DOC-01` stays open until they land.

Doing DQT alone was a deliberate sequencing decision, not an oversight: the
gate's value is per-repo with no technical coupling between the three, and
14 of the 30 baselined violations sit in `common/models.py`, which units 5 and
6 of `docs/PLAN-TDD.md` rewrite. Delaying DQT's gate to bundle three repos
would let those rewrites land ungated — which is precisely what the task
exists to prevent.

**Count drift, and what was fixed rather than baselined.** The roadmap records
29 violations for `DQT` measured 2026-08-12; re-measured on `c80eb63` the tree
had **31**. The difference is code added since that measurement, so the
acceptance criterion's "exact counts above" is no longer literally
satisfiable. Ratchet mode tolerates existing debt but forbids growth, so debt
introduced by our own recent work was **fixed, not baselined**:
`src/dqt/exceptions.py` did not exist on 2026-08-12 — it was created by
`DQT-03` — and its `missing-example` violation was repaired by writing the
`Example` block the standard requires. The remaining **30** entries are
genuine pre-existing debt in `common/models.py` (14), `ui/app.py` (12) and
four single violations elsewhere; `DOC-02` exists to pay them down.

**Gate proof.** With a baseline matching the tree the gate exits `0`; with a
public function carrying no docstring planted in `src/dqt/`, it exits `1` and
names both the module and the function; with the plant removed it returns to
`0`. Note `NEW-L` below: the committed baseline is in POSIX form because CI
runs on `ubuntu-latest`, and the tool does not normalise path separators, so
the gate is not runnable locally on Windows against that file without
regenerating it.

---

## 2. New defects — no roadmap ID yet

Found by reading source on 2026-08-17. Each needs an ID assigned by whoever owns
the roadmap; the labels below are placeholders, deliberately in a separate range
so they cannot be mistaken for roadmap IDs.

### `NEW-A` · `dimension` carries two incompatible meanings — **fixed**

**Fixed:** 2026-09-05 on branch `new-a-dimension`. `DQMetric.dimension` is now
`DQDimension | None` (the closed six-value `Literal`, exported from `dqt` as
§0.1 requires) and raw measurements moved to a new `metric_name` field.
`__post_init__` enforces exactly one of the two and rejects a dimension
outside the set; four `CHECK` constraints plus one table-level check put the
same rules in the DDL, so direct SQL cannot store what the model would
refuse. The natural-key index now coalesces both fields, closing the
duplicate-row hole that making `dimension` nullable would otherwise open.

**Severity:** high — silently wrong output · **Blocks:** any per-dimension
scoring, trend, or filter

`DQMetric.dimension` and `DQIssue.dimension` are free-form `str`, and the
emitters disagree about what the field means:

| Emitter | Written to `dimension` | Actually a DQ dimension? |
|---|---|---|
| `diagnostics.py` | `completeness` | yes |
| `rules.py` | whatever the rule declares | yes |
| `metrics.py` | `table_count`, `column_count`, `average_completeness` | **no — metric names** |
| `profiling.py` | `row_count`, `completeness` | mixed |

Any `GROUP BY dimension`, per-dimension score, or dimension filter is therefore
wrong today, and the closed six-value vocabulary in `CONVENTIONS-DQT.md` §0.1
cannot be enforced while this holds.

Proposed fix: add a closed `DQDimension` type; add a separate `metric_name` field
to `DQMetric`; make `dimension` optional on `DQMetric` (a row count is a
measurement, not a quality dimension); add `CHECK` constraints on
`run_metrics.dimension`, `run_issues.dimension`, `run_issues.severity`,
`runs.status`. The store is a local SQLite artifact — recreate rather than
migrate, and document that older store files are unreadable.

Interacts with `DQT-05`: the `cleansing_log` table lands in the same DDL, so
doing these together avoids two schema breaks.

### `NEW-B` · `run()` cannot report failure — **fixed**

**Severity:** was high — silent failure that looks like health ·
**Fixed:** landed before 1.8.0. `PipelineResult.stage_errors` exists and
`run()` derives `status` from actual outcomes: `failed` when a chaining stage
broke, `partial` when a facet did, `success` otherwise. Failed and partial runs
are persisted, so `runs.status` can hold all three.

Held by `tests/unit/sql/test_pipeline.py::TestRunReportsFailure`, including
`test_a_broken_facet_is_persisted_as_partial`, which asserts the degraded status
reaches the store rather than only the returned object.

The original finding, kept for the record:

`run()` hardcoded `result.status = "success"` and wrapped no stage in
`try/except`. A failing stage raised before anything was persisted, so
`runs.status` could only ever hold `success`. Any alert built on "failed runs"
reported zero forever.

A later gap in the same area, found by the 2026-12-13 audit and fixed with it:
stages 1-3 were wrapped per-stage but stage 4 onward ran bare, so one facet
raising escaped `run()` entirely and contradicted the CLI's documented
"reports rather than raises" contract. `run()` now contains every facet stage
and records the failure as a `StageError`, which is what makes `status` read
`partial`. Held by `TestAFailingFacetDegradesTheRunRatherThanKillingIt`.

### `NEW-C` · Six modules have zero unit tests — **fixed**

**Severity:** was medium — the coverage gate did not see them ·
**Fixed:** all six now have tests, each passing.

| Module | Test file(s) |
|---|---|
| `profiling.py` | `test_profiling.py`, `test_profiling_cost.py` |
| `diagnostics.py` | `test_diagnostics.py` |
| `metrics.py` | `test_metric_rollups.py` |
| `monitoring.py` | `test_drift_detection.py` |
| `schema_discovery.py` | `test_schema_discovery.py` |
| `reports.py` | `test_pdf_report.py`, `test_report_charts.py`, `test_report_contract.py` |

The coverage floor is now **95**, not 80 (`pyproject.toml`), so the "gate
passes on the strength of the modules that *are* tested" problem is closed from
both ends.

The original finding, kept for the record:

`profiling.py`, `diagnostics.py`, `metrics.py`, `monitoring.py`,
`schema_discovery.py`, `reports.py` had no tests. The 80% gate passed on the
strength of the modules that *were* tested, which is how a coverage gate lies.

### `NEW-D` · `src/dqt/ui/` is untested and undocumented — **fixed**

**Severity:** was medium · **Fixed:** `tests/unit/ui/` holds eight test files,
all passing, and `src/dqt/ui/pages.py` renders six HTML screens over the six
frozen JSON endpoints.

The hard constraint below is held: no screen or endpoint exposes a cleansing
apply action, and `tests/unit/ui/test_app_exposure.py` checks the exposed
surface. The dashboard also refuses to bind a non-loopback address unless
`--allow-unauthenticated-remote-access` is passed, because it has no login.

The original finding, kept for the record:

`ui/api.py` was a working read-only data-access layer over `RunStore` returning
plain dicts; `ui/app.py` a FastAPI skeleton. Behind the `ui` extra. No tests, no
frontend, and no mention in any conventions doc.

The boundary design was sound — no domain models cross it — and is preserved as
the single data path for every consumer.

Hard constraint, still in force regardless of what `DQT-03`/`DQT-05` make
technically possible: **the UI must not expose a cleansing apply action.** A
destructive database operation should require a deliberate CLI invocation; the
friction is the feature.

### `NEW-E` · `PipelineResult.external_analyses` is written and never read — **fixed**

**Severity:** low · **Fixed:** 2026-09-04 on branch `bridges-b1-b3`

The field existed; `reports.py` rendered no panel from it. A field nothing
reads is a promise nothing keeps.

`reports.py::_external_section` now renders it. The panel is omitted entirely
when no bridge ran rather than rendered empty, because an empty "Missing Data"
heading reads as "we looked and found nothing", which is a different claim
from not having looked. It names the analyser and the sampled row count: a
figure computed by a sibling package carries a different warranty from one DQT
computed, and a ratio shown without its sample size presents an estimate as a
census.

### `NEW-F` · No retention policy for `RunStore`

**Severity:** low, until monitoring is real

No pruning code exists. A long-running monitoring deployment grows the store
without bound. Decide a policy — keep N runs, or runs younger than D days, per
connection — and delete through the foreign keys rather than around them.

### `NEW-G` · `monitor()` is a stub — **fixed**

**Severity:** was low — honestly declared, so not a lie, just absent ·
**Fixed:** shipped in 1.6.0. `sql/monitoring.py` compares a run against the
stored previous one and `drift_issues()` reports falls only, so a healthy table
does not generate noise about improvement. A first run has nothing to compare
against and reports no drift.

Held by `tests/unit/sql/test_drift_detection.py`. It was unblocked by `NEW-A`,
which is the order this entry originally proposed.

The original finding, kept for the record:

`monitor()` returned its input unchanged. The storage layer already kept
per-run metrics, so the data was there; what was missing was comparison across
runs. Blocked on `NEW-A` — trending a field that meant two things produces
confident nonsense.

### `NEW-H` · CLI silently dropped `rule_files` from `--config` — **fixed, needs a roadmap ID**

**Severity:** was high — silent false negative; **Status: fixed** on branch
`new-h`, not yet assigned a roadmap task ID.

`cli.py::_build_pipeline_config` built a `DQPipelineConfig` from the parsed
config-file dict but forwarded every filter key (`exclude_schemas`,
`include_tables`, `exclude_tables`) except `rule_files`. The practical effect:
`dqt profile --config x.yaml` with `x.yaml` naming `rule_files:` ran the full
pipeline and reported zero rule-engine issues — completeness diagnostics still
fired, but every declared rule (`NOT NULL`, `UNIQUE`, `range`, `regex`) was
silently skipped, with no error or warning. Measured directly: the same rule
file driven through `DQPipelineConfig(rule_files=[...])` in Python reported
issues that the CLI path, given an equivalent `--config` file, did not.

Fixed by forwarding `file_cfg.get("rule_files", [])` into the built
`DQPipelineConfig`, proven by a red-then-green test pair in
`tests/unit/test_cli.py` (`test_build_pipeline_config_forwards_rule_files`,
`test_profile_cli_applies_rule_files_from_config`) driven through `main()`
against a hand-seeded SQLite fixture with one enumerated `NOT NULL` violation.
No CLI-level rule-file flag exists; this fix only closes the config-file path.

---

### `NEW-Y` · `save_run` uses `OR IGNORE`, which swallows CHECK violations — **fixed**

`save_run` inserts with `INSERT OR IGNORE` so that re-saving a run is
idempotent — a deliberate and correct choice for the `runs` row.

The side effect is that `OR IGNORE` also ignores **constraint** violations. A
`DQMetric` whose `dimension` is not one of the six the CHECK constraint
allows is not refused; the row is silently dropped, and the run is saved
without it. The metric was computed, the store accepted the save, and the
number is gone.

Found while writing `NEW-T`'s rollback test, which tried to use a CHECK
violation to force a mid-save failure and could not.

Not fixed here because the right answer is a decision, not an edit: either
idempotency moves to `ON CONFLICT (run_id) DO NOTHING` on the `runs` row
alone, leaving the child inserts strict, or the constraint violation is
caught and reported as a `StageError`. The first is a schema change; the
second changes what `save_run` raises. Both are more than a drive-by.

Reachable in practice only through a hand-built `DQMetric`, since
`DQDimension` is a `Literal` that `mypy --strict` enforces at every call site
inside DQT.

**Fixed 2026-12-15**, on branch `fix-new-q-new-y-dimension-integrity`,
together with NEW-Q — the owner chose both of the entry's candidate homes,
in measured form:

- **Idempotency moved to keyed `ON CONFLICT ... DO NOTHING`** on all four
  inserts: `ON CONFLICT(run_id)` for `runs`, `ON CONFLICT(issue_id)` for
  `run_issues`, `ON CONFLICT(run_id, rule_name)` for `run_rule_results`,
  and targetless `ON CONFLICT DO NOTHING` for `run_metrics` — its
  idempotency key is the expression-based UNIQUE index (the COALESCEd
  natural key), which a conflict target cannot express. The entry called
  this "a schema change"; it is not — every key already existed and the DDL
  is untouched. That assessment is corrected here rather than quietly.
- **Constraint violations now raise.** Measured, not remembered: SQLite
  resolves key conflicts under `DO NOTHING` but raises `IntegrityError`
  for CHECK and NOT NULL violations, and the failing save rolls back — a
  refused save persists nothing, not even the `runs` row inserted before
  the bad issue.
- **The pipeline contains the failure** (the entry's second option): a save
  that raises becomes `StageError(stage="persist")` with `status="failed"`,
  and the HTML report still renders — `run()` keeps its contract of
  reporting rather than raising.

The "reachable only through a hand-built `DQMetric`" caveat above was
already too narrow when written: NEW-Q's found case was the rules path, and
`DQIssue.dimension` is a free-form `str`. Both ends are now closed — at load
time (NEW-Q's `RuleConfig` guard) and at save time (this fix).

Held by
`tests/unit/common/test_storage.py::TestSaveRunIsStrictAboutConstraints` (an
out-of-set issue dimension raises; a refused save persists nothing —
rollback, not a half-written run; a negative target count raises, proving
the fix is the statement family, not one column) and
`tests/unit/sql/test_pipeline.py::TestPersistenceIsStrictAndContained`. The
idempotency the old `OR IGNORE` provided is pinned by the pre-existing
re-save tests, which stayed green through the rewrite.

Transcript (red → fix → green), `storage.py` + `pipeline.py` stashed:

```
$ python -m pytest tests/unit/common/test_storage.py tests/unit/sql/test_pipeline.py \
    -k "StrictAboutConstraints or StrictAndContained"          # pre-fix
FAILED ...::test_an_issue_with_an_out_of_set_dimension_raises       (DID NOT RAISE)
FAILED ...::test_a_refused_save_persists_nothing                    (DID NOT RAISE; runs row survived)
FAILED ...::test_a_negative_target_count_raises                     (DID NOT RAISE)
FAILED ...::test_a_persistence_failure_is_reported_as_a_failed_run  (IntegrityError escaped run())
4 failed

$ python -m pytest ...                                          # post-fix
4 passed
```

---

### `NEW-T` · `RunStore` never closes its connections — **fixed**

Every method opens one with `with self._connect() as conn:`. In `sqlite3` that
context manager is a **transaction**, not a close — it commits or rolls back
and leaves the connection open, so each call leaks one until garbage
collection. `pytest` shows it as a stream of
`ResourceWarning: unclosed database` under `--cov`, where collection timing
differs enough to surface it.

Long-standing, not introduced by `NEW-S` — the warning count is unchanged
across that unit (29 either side). Found while reading the module for it.

Not fixed there because the fix is not a one-liner: wrapping the same
connection in `closing()` as well as the transaction manager changes the
nesting order of commit and close, and that is a change to when data is
durable. It deserves its own unit with its own tests rather than a drive-by
edit inside a schema change.

Cost today is bounded — the store is a local SQLite file and the process is
short-lived — but a long-running consumer of `dqt.ui.api` (which is exactly
what the dashboard in `docs/PLAN-VIZ-UI.md` will be) opens one per request.

**Fixed 2026-09-06** by `RunStore._transaction()`, a context manager that owns
both the transaction and the close, in that order: the inner `with conn`
commits or rolls back, and only then does `finally` close. All sixteen call
sites go through it. The suite's `ResourceWarning` count went from 404 to
**zero**.

---

### `NEW-U` · `deduplicate` never worked through the supported API — **fixed**

`DQT-05` replaced `apply_cleansing` with `cleanse_plan` / `cleanse_apply` /
`revert` and deprecated the old one. For `deduplicate`, the replacement had
three independent breaks, each fatal on its own, on every dialect:

1. `RunStore.save_cleansing_log` wrote `before_value` raw. `deduplicate`'s is
   the whole deleted row as a dict, which `sqlite3` cannot store.
2. `cleanse_apply` replayed every change as an `UPDATE` of `column_name`,
   which is `None` for a table-level deletion — so the statement read
   `SET "None" = ?`.
3. `revert` did the same, against a row that no longer existed.

Only the deprecated path handled the operation, because it performs the
delete inline and returns its log in memory, so nothing had to survive
storage.

**The process failure is worth more than the bug.** `docs/API-STABILITY.md`
§4 already says the replacement must exist *and be at least as capable*
before a deprecation is announced. Nobody checked that for this operation,
and no test asked. Found only when `GATE-03` demanded a round trip on a real
server — which is the argument for that rung existing.

Fixed 2026-09-06 with the log stored as JSON (schema version 3), a `DELETE`
on apply, and an `INSERT` of the recorded row on revert.

---

### Update 2026-09-05 — all three dialects run against live servers

`DQT-08`'s one admitted gap is closed. Its own PR said no assertion touched a
live SQL Server and that the ODBC connection string and `INFORMATION_SCHEMA`
queries were tested as SQL text only; twelve tests now exercise them against
a real instance in CI, alongside eleven for PostgreSQL.

Both suites fail the build if they *skip*, because a skipped suite reports
green and proves nothing — and these jobs exist to produce evidence.

What the two runs found is worth recording as a pattern rather than two
incidents. PostgreSQL's first run failed immediately and surfaced `NEW-M`;
SQL Server's passed on the first attempt. The difference is not luck. The
PostgreSQL gap was in `cleansing.py`, written long before the dialects layer
existed and never revisited; the SQL Server dialect was written *after*
`DQT-08` established the seam, against a protocol that made the dialect's
obligations explicit. Code written against a stated contract survived contact
with reality; code that predated one did not.

### `NEW-M` · Cleansing addresses rows by SQLite's `rowid` — **fixed**

**Severity:** high — cleansing is unusable on PostgreSQL · **Found:** 2026-09-05,
by the first CI run that ever pointed DQT at a real PostgreSQL server

`sql/cleansing.py` locates rows with `rowid`: `SELECT rowid AS dqt_row_id`,
`UPDATE ... WHERE rowid = ?`, and `row_key={"rowid": ...}` in the log. `rowid`
is a SQLite implementation detail. PostgreSQL raises

    psycopg.errors.UndefinedColumn: column "rowid" does not exist

so `cleanse_plan`, `cleanse_apply` and `revert` all fail there. `DQT-08` moved
identifier quoting, the read-only incantation and regex matching into the
dialects; row identity was missed because nothing exercised cleansing on a
second dialect. It stayed invisible for the same reason the `read_only` gap
did: PostgreSQL was declared supported and never run.

**Not a one-line substitution.** Three distinct problems:

1. `_standardize` and `_lookup_correct` need only a row locator, so a dialect
   method returning `rowid` / `ctid` / `%%physloc%%` would carry them.
2. `_deduplicate` orders by `MIN(rowid)` / `MAX(rowid)` to choose which
   duplicate to keep. PostgreSQL has no aggregate over `tid`, so there is no
   direct translation — the "keep first" rule has to be re-expressed, most
   likely over the primary key.
3. **`ctid` is not stable.** It changes when a row is updated and can move
   under `VACUUM FULL` without the data changing at all. A `plan_id` is
   applied and reverted in a later process, so a plan holding `ctid`s could
   address the wrong rows. The plan fingerprint catches a data change but not
   a physical relocation.

Proposed fix: address rows by **primary key** where the table has one, which is
stable, portable, and what an audit log should record anyway; fall back to a
dialect-provided physical locator only for tables without one, and say plainly
in the docs that cleansing such a table is best-effort. Refuse rather than
generate invalid SQL where a dialect cannot express the operation at all.

**Fixed 2026-09-05** on branch `new-m-row-identity`, by the proposed route.
`src/dqt/sql/row_identity.py` resolves identity to the primary key where the
table has one; SQLite falls back to `rowid`, and PostgreSQL and SQL Server
report no locator at all, so cleansing a keyless table there refuses with a
message naming the table and the fix rather than failing inside a query.

All three problems above are addressed rather than worked around.
Deduplication's `MIN(rowid)` ordering became a `ROW_NUMBER()` window
function, which is portable across SQLite 3.25+, PostgreSQL and SQL Server
and handles a composite key without an aggregate. Primary-key discovery was
added to all three dialects, `LEFT JOIN`ed so a keyless table is still
discovered rather than vanishing. The `xfail(strict=True)` that tracked this
is gone, as intended.

### `NEW-K` · `expression` is documented as accepting SQL, but does not — **fixed**

**Severity:** was medium — a false docstring on a public field ·
**Fixed:** 2026-12-13. Both docstrings (`Rule.expression` and
`RuleConfig.expression`) now describe the closed keyword set, say plainly that
a SQL fragment is **not** executed, and state that an unknown value produces an
error-severity issue rather than running.

The narrowing to a `Literal` proposed below is still open and still needs an
owner decision: it moves enforcement from dispatch time to validation time,
which changes what a caller observes.

The original finding, kept for the record:

`common/models.py` documented `RuleConfig.expression` as "A DSL keyword or SQL
fragment defining the check". There was no SQL-fragment path. `sql/rules.py`
normalised the field and dispatched over a closed set, emitting an
error-severity `DQIssue` for anything else. A SQL fragment placed in that field
was not executed; it was reported as an unknown expression.

The docstring was therefore false, and it undersold the design: a closed
keyword set has **no SQL injection surface at all**, which is a stronger safety
property than the docstring implied. `DQT-02` parameterised the rule
*parameters*; this field was never an injection vector in the first place.

### `NEW-L` · `doc_audit.py` baseline keys are not portable across platforms — **fixed 2026-12-21**

**Severity:** medium — the gate cannot be run locally on Windows · **Blocks:**
nothing in CI · **Found:** 2026-09-04, while landing `DOC-01`

`Violation.key()` is `path::qualname::rule`, and `path` is emitted with the
**native** separator. The tool never normalises it: a baseline written on
Windows contains `src\dqt\common\models.py::...`, one written on Linux
contains `src/dqt/common/models.py::...`, and neither is accepted by the other.
Every entry then reads as a new violation and the gate exits `1`.

Consequence for this repo: `.doc_audit_baseline.json` is committed in POSIX
form because the gate's enforcement point is CI on `ubuntu-latest`, where it is
correct and green. A developer on Windows cannot run the gate locally against
the committed baseline without regenerating it first.

This is **not** `DOC-04`. `DOC-04` concerns two symbols colliding on one
`path::qualname::rule` triple — the roadmap measures `data-quality-toolkit` at
0 colliding keys. This is a separate portability defect in the same `key()`
function, and both are fixed in the same place.

Proposed fix: normalise the path to POSIX form inside `Violation.key()`
(`PurePath(path).as_posix()`) before composing the key, then regenerate every
baseline. The tool is vendored verbatim from the engineering standard and the
roadmap says not to rewrite it, so this must be fixed upstream in the standard's
copy and re-vendored — not patched here.

**Fixed 2026-12-21**, by the proposed route and in the proposed order:
`Violation.key()` now normalises the path with
`pathlib.PurePath(self.path).as_posix()` before composing the key. The fix
landed in the standard's copies first (`aghili-engineering-standards` and
`consilient-engineering-standards`, the two installed editions whose DQT
tracks are identical) and was then re-vendored here — all three copies are
byte-identical again (same SHA-256). Measured, not remembered: on Windows a
planted-violation tree now writes `src/pkg/mod.py::f::missing-docstring` —
forward slashes — and the tool accepts that baseline back (exit 0); a Linux-
written baseline is the same string, so both directions now work. No
baseline needed regenerating here: this repo runs the gate at zero tolerance
with no committed baseline file. Doctests: 17 passed, including the new
`key()` example. **Caveat, recorded so it is not lost:** the "upstream"
copies fixed here are this machine's snapshots of the standard
(`E:\Projects\temp\skill\…`); if the standard is distributed from another
home, the same one-line fix must land there before the next re-vendor, or the
fix regresses.

### `NEW-M` · The declared version claimed a release that never happened — **fixed**

**Severity:** was low — a false claim, not a runtime fault · **Found:**
2026-09-04 · **Fixed:** the project is at **1.8.0** with tagged releases
(`v0.5.0` … `v1.8.0`); `CHANGELOG.md` records each. Re-checked 2026-12-13.

The original finding, kept for the record:

`pyproject.toml` and `src/dqt/__init__.py` both declared `0.1.0` from the
beginning, while `git tag -l` was empty, no package had been published, and
`docs/PLAN-TDD.md`'s own cut line defined v0.1 as its units 1-9 — of which
three had landed. The number asserted a release that did not exist and a
maturity the project had not reached.

A version string is a claim, and `docs/HONESTY-GATE.md` governs claims. Fixed
by setting `0.1.0.dev0`, which stated the intent without asserting the release.
`0.1.0` became true when units 1-9 landed and the tag was cut.

Held by `tests/unit/test_version.py` and
`tests/unit/test_docs_match_the_code.py`, which pin the version string across
`_version.py`, `pyproject.toml`, `README.md` and `docs/00-START-HERE.md` so the
four cannot drift apart again.

Remaining gap: there is still no release process — no tagging convention, no
deprecation policy, and until now no `CHANGELOG.md`. `CHANGELOG.md` is added
alongside this fix; the other two are listed as hard gates for 1.0.0 in
`docs/PROPOSAL-v1.0-roadmap.md` and need an owner decision.

> **Updated 2026-12-13, at the 1.9.0 cut.** Two of the three gaps named above
> closed de facto since this entry was written, and the 1.9.0 release follows
> the resulting shape: the tagging convention exists — annotated `vX.Y.Z`
> tags on the release-merge commit, `v0.5.0` … `v1.9.0` — and the deprecation
> policy is written in `docs/API-STABILITY.md` §4 (deprecate with a
> `DeprecationWarning`, wait at least one minor, remove in a major, with the
> replacement existing and at-least-as-capable first), which the one live
> deprecation (`apply_cleansing`) follows. What still lacks an owner decision
> is the *written* release process — the PROPOSAL's hard-gate list. The
> practical shape is now demonstrable from this cut: bump the pinned version
> sites, finalise the CHANGELOG section, PR, merge, tag, publish the GitHub
> Release.

### `NEW-N` · `revert()` overwrites post-apply edits without warning — **fixed**

**Severity:** high — silent data loss on a write path · **Found:** 2026-12-13
audit · **Fixed:** 2026-12-13, on branch `audit-remediation-2026-12-13` (PR #85).

`cleanse_apply` refuses a plan whose fingerprint no longer matches the data,
but `revert` replayed its log unconditionally. A DBA who applied a plan, then
fixed something by hand, then reverted had the hand fix silently overwritten
by the plan's recorded before-values — destroying work that exists in no log,
while the revert itself reported success. The deduplicate shape was worse in
kind: a row reinserted by hand after the plan deleted it met a blind
`INSERT`, which on a primary-keyed table crashes with a raw
`sqlite3.IntegrityError` and on a `rowid`-addressed table duplicates the row.

The gap was disclosed in `docs/GETTING-STARTED.md` ("Known gap, being fixed")
and listed in `docs/00-START-HERE.md` §3.2 — which claimed it was "tracked in
`docs/BACKLOG.md`" when no entry existed here. A document pointing at a
record that does not exist is the same defect this section exists to prevent,
in miniature; this entry is that record. Per §2 it carries a `NEW-x`
placeholder until the roadmap owner assigns a real ID.

> **Renumbered the day it landed, and the miss is worth recording.** This
> entry was first numbered `NEW-Z`, which is already this repo's sampling ID
> (`CHANGELOG.md` 1.1.0; the ID lives in `models.py`, `test_sampling.py` and
> the CHANGELOG, not in this file). An enumeration of `BACKLOG.md` alone
> missed it — the same enumerate-one-source failure this section's own
> history is full of. The free letters at landing time were N, O, P, Q, R.

**The fix** mirrors the apply-side guard. Before writing anything, `revert`
checks every log entry against the live data (`cleansing.py`
`_assert_untouched_since_apply`):

- a value change must still hold the value the plan wrote. The comparison is
  done in SQL, so the column's own affinity governs it — the same rules that
  governed the write — and is NULL-safe, so a row edited to NULL is caught
  rather than compared against nothing.
- a deleted row must still be absent, because undoing a deletion is an
  INSERT and a row that exists again would get a second copy.

Any mismatch raises `CleansingError` naming up to five changed entries and
counting the rest, and writes nothing. Cost: one indexed SELECT per log
entry, addressed by the row identity (the primary key where the table has
one) — the cost grows with the plan's change count, not with the table size.

Owner decision, 2026-12-13: hard refusal (not warn-and-proceed, and not a
`force` escape hatch). A caller who followed the documented guidance — do not
revert a plan on a table changed since it was applied — never sees the new
exception; one who ignored it was relying on silent destruction.

Held by `tests/unit/sql/test_revert_stale_check.py`: five refusal tests (the
red side of the honesty-gate transcript below) and two round-trip tests that
guard against false positives — an untouched plan still reverts exactly, for
both operations.

Transcript (red → fix → green), against the tree at `df16968`:

```
$ python -m pytest tests/unit/sql/test_revert_stale_check.py -v     # pre-fix
FAILED ...::test_a_value_edited_after_apply_is_not_overwritten   (DID NOT RAISE)
FAILED ...::test_a_row_deleted_after_apply_is_reported            (DID NOT RAISE)
FAILED ...::test_a_value_set_to_null_after_apply_is_caught        (DID NOT RAISE)
FAILED ...::test_a_reinserted_deleted_row_is_not_duplicated       (sqlite3.IntegrityError: UNIQUE constraint failed: people.id)
FAILED ...::test_the_refusal_names_what_changed                   (DID NOT RAISE)
PASSED ...::TestRevertStillWorksWhenNothingChanged (2 tests)
5 failed, 2 passed

$ python -m pytest tests/unit/sql/test_revert_stale_check.py -v     # post-fix
7 passed
```

### `NEW-O` · `regex` rules on SQL Server — **open — capability probe landed 2026-12-15; native support dormant until a server has REGEXP_LIKE**

**Severity:** medium — a capability gap, not a defect; the refusal is honest
and test-held · **Found:** 2026-12-13, competitive survey · **Status:** open,
needs a live server (owner decision recorded 2026-12-13: SQL Server is the
first-class target; both its weaknesses were to be closed "in the most
complete form" — the read-only one is closed, see `S1` in CONVENTIONS and
`examples/mssql_read_only_login.sql`; this one is the other half).

`regex` rules are refused on SQL Server
(`sqlserver.py::regex_not_matching_predicate`): T-SQL has no regex operator.
The LIKE translation was analysed and **rejected** for three reasons, recorded
here so nobody re-litigates it without the facts:

1. **Collation-dependent case.** `LIKE` is case-sensitive only when the
   database collation is; default collations are case-insensitive, while
   DQT's regex semantics on SQLite and PostgreSQL are case-sensitive. A
   translation silently changes the rule's meaning per server — the
   "different-but-plausible answer" this dialect's refusal exists to prevent.
2. **No character classes.** `[^@]+@[^@]+` — email and phone patterns — has
   no LIKE equivalent, so the translatable subset (literals, `.`, `.*`,
   anchors) covers none of the common cases.
3. **The binary workaround breaks Unicode.** Forcing a binary collation
   restores case but makes `_` match bytes instead of characters — corrupting
   multi-byte text, including Persian.

**What unblocks it:**

1. **A live server.** Reports — unverified from the development environment
   (learn.microsoft.com unreachable, no 2025 instance available) — that SQL
   Server 2025 adds `REGEXP_LIKE`. The owner is providing a server; once its
   version and function surface are known, native support lands in the same
   method behind a connection-level capability probe (the `probe_read_only`
   pattern), tested against that server and, where the CI container version
   has it, in CI.
2. **If the owner accepts narrower semantics:** a collation-probed LIKE
   subset — translate only literals, `.`, `.*` and anchors, only when the
   database collation is case-sensitive, refuse everything else with a named
   error. Shippable, but per reason 2 above it covers none of the common
   email/phone cases, and CI would need a case-sensitive-collation test
   database.

**What must not happen:** shipping a translation that silently changes case
semantics on default-collation servers. That is the repo's founding failure
mode — a stated contract and an actual behaviour that disagree — in a new
shape.

**Update 2026-12-15 — mechanism landed, support dormant.** Owner directive:
«نباید محدود به ورژن سرور باشی. باید ورژن آگناستیک باشی» — DQT must not ask
the server's *version*, only what it can *do*. Implemented exactly that:

- **The capability probe** (`sqlserver.py::_probe_regexp_like`): one
  harmless SELECT verifies `REGEXP_LIKE` in the precise shape the native
  predicate emits — a matching pair must answer truthy, a non-matching
  pair falsy. A swapped argument order would still *execute* (both
  arguments are strings) and answers 0/1 to the probe — failing loudly,
  never earning the native predicate. Cached per DSN per process; "absent"
  is an answer and is cached, while connectivity failure and unexpected
  semantics are not answers and are not (the former raises naming
  connectivity, the latter refuses loudly). No pyodbc installed → absent,
  uncached: the standard refusal, exactly as before probing existed.
- **The native predicate** (`<col> IS NOT NULL AND NOT REGEXP_LIKE(<col>,
  ?)`) fires only on a server that demonstrated the semantics — the same
  explicit NULL guard and single bound placeholder the SQLite/PostgreSQL
  predicates carry. The engine threads the DSN through `_compile_check` →
  `_fragment_regex` → the dialect; no dialect-name branching anywhere
  (arch_audit clean). The protocol's new `connection_config` parameter is
  optional: every two-argument caller keeps working unchanged.
- **Measured facts, recorded so nobody re-investigates:** the owner's
  server (172.16.1.119, SQL Server 2019 Enterprise RTM-CU24,
  15.0.4345.5, collation `SQL_Latin1_General_CP1_CI_AS`) answers error 195
  — "not a recognized built-in function name" — to all four `REGEXP_*`
  names (2026-12-15, Windows-auth probe; zero business data touched). The
  CI's 2022 container refuses identically —
  `test_a_regex_rule_is_refused_rather_than_silently_passing` exercises the
  probe path on every CI run. The 2025 reports remain reports: no live
  server with `REGEXP_LIKE` exists in DQT's reach — and the probe *is* the
  verification: the first capable server activates native support
  automatically, no code change.
- **Live proof on the owner's server:** `dqt check` with a regex rule over
  `Auction_DM` → probe → absent → the named refusal, exit 1, message
  byte-identical to before probing. The absence branch is live-tested on
  the owner's actual server.

**What still blocks "full support":** a server that *has* the function. The
owner's is 2019; the CI container is 2022. Until a 2025 (or later) instance
exists — here or in CI — the native branch is proven by injection only
(stub probe, semantic assertions, engine threading:
`tests/unit/sql/test_regex_capability.py`), disclosed as such in the
docstrings and the PR. Option 2 (the collation-probed LIKE subset) remains
an owner decision and would additionally refuse on the owner's own server:
its collation is case-insensitive (`SQL_Latin1_General_CP1_CI_AS`), and
option 2 converts only case-sensitive-collation databases.

### `NEW-AF` · Profiling was broken on both production dialects — **fixed**

**Severity:** high — PostgreSQL profiling failed outright on an ordinary
schema, and a crashing SQL Server profile silently discarded an otherwise
successful run · **Found:** 2026-09-24, by reproducing each defect against a
live SQL Server 2022 instance and against the PostgreSQL manual ·
**Merged:** 2026-12-13 via PR #84, rebased onto the post-audit `main`.

> **The delay is part of the record.** This fix sat in an open, conflicting PR
> for ~2.5 months while the repo's own CI stayed green — because the CI
> integration seed tables only use `INTEGER`/`TEXT` columns, and every defect
> below fires on `numeric`/`date`/`uuid`/`varbinary`/`money`/`bit` types that
> no seed table contained. A green suite that never exercises the broken
> shape is the repo's founding failure mode wearing a disguise; this PR's own
> tests add the type coverage the original gap exposed
> (`TestProfilingAcrossPostgresqlTypes`, `TestProfilingAcrossSqlServerTypes`).

Seven confirmed defects, all in `SqlProfiler` (`src/dqt/sql/profiling.py`)
and the dialect layer:

1. **Raw driver values in metric metadata crashed persistence.**
   `SqlProfiler.build_metrics` copied `column.min_value`/`max_value` into
   `DQMetric.metadata` unchanged. `RunStore._metric_row` then called
   `json.dumps(metric.metadata)` with no `default`, so a `Decimal`
   (`numeric`/`decimal`/`money`), a date/datetime/time, raw bytes, or a
   `uuid.UUID` raised `TypeError` inside `_persist` — outside `run()`'s
   stage guards. Every stage had already succeeded; nothing was stored, and
   no report was written.
2. **PostgreSQL: `SqlProfiler._is_text_like` misclassified every
   orderable-but-not-numeric type as text** — `date`, `timestamp`, `time`,
   `interval`, `boolean`, `uuid` — and asked for
   `COUNT(DISTINCT LOWER(TRIM(col)))` over them. PostgreSQL has no implicit
   cast to `text`, so the table's one aggregate query failed outright.
3. **`COUNT(DISTINCT col)` was emitted for types the engine cannot compare
   for equality at all**: PostgreSQL `json`, `xml`, and the geometric types
   (`point`, `line`, `lseg`, `box`, `path`, `polygon`, `circle`); SQL Server
   `text`, `ntext`, `image`, `xml`, `geography`, `geometry`.
4. **SQL Server: `MIN`/`MAX` over `bit`** raised `Msg 8117`.
5. **SQL Server: a bare `AVG(col)` over an integer column truncated**
   (`AVG(1, 2)` returned `1`) **and could overflow** once the sum passed the
   `int` range (`Msg 8115`).
6. **PostgreSQL: `avg(money)`, `min`/`max(boolean)`, `min`/`max(uuid)`** do
   not exist.
7. **Consistency was blind under a case-insensitive collation.** The raw
   distinct count ran under the column's own collation, so on SQL Server's
   default `*_CI_AS` collation (and SQLite `COLLATE NOCASE`), `'Tehran'` and
   `'tehran'` were already one value to the raw count itself — raw distinct
   equalled folded distinct, and consistency reported a false `1.0` exactly
   where it should have flagged the variant.

Fixed by adding four methods to the `Dialect` Protocol
(`src/dqt/sql/dialects/base.py`) — `supports_distinct`, `is_text_type`,
`mean_expression`, `exact_text_expression` — implemented per dialect, and
asked by the profiler instead of inferred. A text column's distinct count
is now taken byte-exact (`exact_text_expression`) regardless of collation,
which is a real behaviour change: see `CHANGELOG.md` under *Changed*. A
small `_json_safe_metadata_value` helper in `profiling.py` makes metric
metadata JSON-native before it is built; `RunStore` additionally serializes
with `json.dumps(..., default=str)` as defence in depth.

Proven by `tests/unit/sql/dialects/test_postgresql_dialect.py`,
`tests/unit/sql/dialects/test_sqlite_dialect.py`,
`tests/unit/sql/dialects/test_sqlserver_dialect.py`,
`tests/unit/sql/test_profiling_dialect_rendering.py`,
`tests/unit/sql/test_profiling_metadata_json_safety.py`,
`tests/unit/sql/test_uniqueness_and_consistency.py`,
`tests/unit/test_column_statistics_reach_the_reader.py`,
`tests/unit/common/test_storage.py`,
`tests/integration/test_postgresql.py::TestProfilingAcrossPostgresqlTypes`
and
`tests/integration/test_sqlserver.py::TestProfilingAcrossSqlServerTypes` —
the last run live against a local SQL Server 2022 instance.

### `NEW-P` · Table-level rules error out on empty tables — **fixed**

**Severity:** medium — a wrong answer in a plausible-looking report ·
**Found:** 2026-12-13, while building the reconciliation rules (reproduced
empirically: `UNIQUE_TOGETHER` on an empty table yields an error issue
`'NoneType' object is not iterable` instead of a verdict) · **Not fixed
here:** out of that task's scope; recorded per the "list what you notice,
fix none of it" rule.

`UNIQUE_TOGETHER` and `FOREIGN_KEY` ride as scalar subqueries in
`SELECT ... FROM <table>`. On an empty table that statement returns **zero
rows**, `_run_aggregate` calls `tuple(None)`, the group query fails, the
per-check retry fails the same way, and the DBA gets an evaluation-error
issue for a table that is fine — it is empty. `CONDITIONAL_NOT_NULL` is a
plain `SUM(CASE ...)`, which always returns one row, so it is unaffected;
the column-level rules are aggregates too and unaffected.

An empty staging table is a normal state, not an edge case, so this fires
exactly when a DBA most wants the verdict ("nothing duplicated — there is
nothing there").

**Fixed 2026-12-15**, on branch `fix-new-p-empty-table-verdicts`. The design
call the entry above deferred is settled as the BACKLOG itself predicted:
`_run_aggregate` cannot recover values a zero-row statement never returned,
so the statement shape changed. `UNIQUE_TOGETHER` and `FOREIGN_KEY` now
compile to a **one-row derived table in the FROM clause** — the shape
`_compile_reconciliation` has used since parity Phase 1.2 — instead of
riding the column-level batch as scalar subqueries. An aggregate query
always answers exactly one row, so an empty table yields the verdict
(0 duplicates / 0 orphans), not an error. The two checks pay for a
statement of their own; the grouping/anti-join work is the same reads it
always was, no longer glued to a neighbour's statement. `CONDITIONAL_NOT_NULL`
(a plain `SUM(CASE ...)`) and every column-level rule are untouched and
still batch.

Held by `tests/unit/sql/test_table_rules.py::TestEmptyTablesGetVerdicts`
(two verdict tests, hand-derived: zero rows means zero violations), with
`TestPersianFixturesOnTheTableLevelShapes` proving the new shape on Persian
text keys per `AGENTS.md`'s Unicode rule, and
`TestTableLevelAndColumnLevelVerdictsCoexist` proving verdict attribution
survives the regrouping.

Transcript (red → fix → green), per `docs/HONESTY-GATE.md` §2 — the fix in
`src/dqt/sql/rules.py` stashed for the red run:

```
$ python -m pytest tests/unit/sql/test_table_rules.py -k EmptyTables   # pre-fix
FAILED ...::test_unique_together_on_an_empty_table_is_a_verdict   (assert 1 == 0: targets_error)
FAILED ...::test_foreign_key_on_an_empty_table_is_a_verdict       (assert 1 == 0: targets_error)
2 failed

$ python -m pytest tests/unit/sql/test_table_rules.py -k EmptyTables   # post-fix
2 passed
```

### `NEW-Q` · A rule dimension outside the closed set is silently dropped at persistence — **fixed**

**Severity:** high — silent loss of findings, the repo's founding failure
mode · **Found:** 2026-12-13, a reconciliation test written against a
stale document name (`dimension: "accuracy"`) ran cleanly and its issue
vanished: `run_issues.dimension` has a `CHECK` over the six-value
`DQDimension` set, and `save_run`'s `INSERT OR IGNORE` (NEW-Y) swallows the
violation without a word. The run reports success; the findings are gone.
**Not fixed here:** the fix is a behaviour change with two candidate homes
and an owner-shaped question between them.

What was fixed the same day: the document that caused the trap.
`00-START-HERE.md` §3.1 claimed the six dimensions include "accuracy"; the
closed set (`common/models.py::DQDimension`, mirrored by the storage
`CHECK`) has always been completeness, validity, uniqueness, consistency,
**referential_integrity**, timeliness. A document pointing at a name the
code refuses is the same defect class this file exists to record.

What remains open, for the owner:

1. **Compile-time guard** — reject a `RuleConfig` whose `dimension` is not
   in `DQDimension`, as an error-severity issue before any query runs.
   Loud, early, and it changes behaviour for any existing rule file that
   carries an out-of-set dimension today (those runs are currently losing
   their issues silently, so "breaking" them is the point — but it is a
   break, and API-STABILITY §3 says a change a correct caller observes is
   not a patch).
2. **Storage honesty** — NEW-Y proper: stop `OR IGNORE` from swallowing
   `CHECK` violations, so any constraint breach surfaces instead of
   deleting a row. Broader blast radius (every insert path), and the
   idempotent re-save behaviour it currently provides has tests of its own.

Either alone narrows the silent-loss surface; both together close it.
Until one lands, rule authors must pick dimensions from the closed set —
the reconciliation docs say so explicitly.

**Fixed 2026-12-15**, on branch `fix-new-q-new-y-dimension-integrity`. The
owner chose **both** homes; the first landed in a form the entry did not
anticipate, and the reason is worth recording:

1. **The guard is a construction-time validator on `RuleConfig.dimension`,
   not a compile-time error issue.** Option 1's "error-severity issue before
   any query runs" cannot work as written: `_evaluation_error_issue` stamps
   `dimension=rule.dimension` onto the issue it produces, so a refusal for
   a bad dimension would emit an issue carrying the bad dimension — an
   issue the store's own CHECK refuses. Before NEW-Y that issue was
   silently dropped (the refusal invisible); after NEW-Y the save would
   raise on it (the run crashing on its own error report). A
   construction-time validator fires before any issue exists — the same
   pattern as the `name_must_be_slug` validator beside it, and the runtime
   twin of `DQMetric.__post_init__`. Membership is exact, matching the
   storage CHECK: `Completeness`, `صحت` and `accuracy` are all refused.
2. **NEW-Y landed with it** (see that entry): the persistence half —
   `ON CONFLICT` strictness, rollback, and the contained `persist` stage
   error. "Both together close it," as this entry predicted.
3. **The CLI exit path came with it, because the guard made it wrong.**
   `load_rules` wraps a rule's `ValidationError` in a `ValueError`, and
   `dqt check` did not catch it: a refused file surfaced as a traceback and
   exit 1 — telling a CI job the data has problems when the run never
   happened (the NEW-V misclassification, for this input class; measured
   before the fix with a space-in-name rule file). `dqt check` now converts
   it to `ConfigurationError` → exit 3, naming the file and the offending
   value. The `profile` path needed no change: its `_settle` containment
   already turns the load failure into `StageError` + `status="partial"`.

Behaviour change, stated plainly: a rule file carrying an out-of-set
dimension now fails at load instead of running — for `check`, exit 3 naming
the file; for `profile`, the rules stage degrades the run to `partial` with
the dimension named in `stage_errors`. Files that were already correct see
no change; a parametrized test pins that all six closed-set values construct
cleanly.

Held by `test_models.py::TestRuleConfig` (refusal, six-value acceptance,
exact case matching, a Persian spelling refused by membership),
`test_config_loader.py::test_invalid_rule_dimension`,
`test_cli_serve_and_check.py::test_a_rule_file_with_an_out_of_set_dimension_exits_three`,
and `test_pipeline.py::TestPersistenceIsStrictAndContained::test_a_rule_file_with_a_bad_dimension_degrades_the_run_to_partial`
— the end-to-end reproduction: before the fix that run reported `success`
while losing its findings.

Transcript (red → fix → green), `models.py` + `cli.py` stashed:

```
$ python -m pytest ... -k "out_of_set_dimension or closed_set or case_insensitive \
    or persian_spelling or invalid_rule_dimension or bad_dimension"   # pre-fix
F......FFFFF    →  6 failed (the 6 passers are the closed-set acceptance guards)

[restore]
............   →  12 passed
```

### `NEW-R` · The `Rule` dataclass is documented as converted by the rules engine — the conversion does not exist — **fixed 2026-12-21**

**Severity:** low — an inaccurate docstring claim, no behavioural impact ·
**Found:** 2026-12-14, during the quarantine work (parity Phase 1.7a):
`common/models.py::Rule` says rules "are loaded from YAML/JSON via
`RuleConfig` and converted to `Rule` instances by the rules engine", but
`apply_rules` consumes `RuleConfig` directly and no such conversion exists
anywhere in `src/`. `CONVENTIONS-DQT-data-model.md` §2.5 repeats the claim.

This is the defect class this file exists to record: a docstring describing
behaviour no test covers — and `AGENTS.md` forbids exactly that ("a docstring
may only describe behaviour a passing test covers").

Two candidate fixes, both owner-shaped:

1. **Fix the documents** — say what is true: `Rule` is the domain shape the
   data model describes; the engine consumes `RuleConfig`. Small, honest,
   and it leaves `Rule` as a documented-but-unwired name.
2. **Wire the conversion** — make the engine actually consume `Rule`. That
   changes `apply_rules`' public surface (frozen by contract) for a
   conversion that would be field-for-field identical today.

**Fixed via option 1**, 2026-12-21: the docstring now says what is true —
`Rule` is the domain shape the data model describes, the engine evaluates
`RuleConfig` directly, and there is no conversion step. Option 2 was not
taken: it would change a public surface frozen by contract to add a
conversion producing a field-for-field identical object. The data-model
doc's honest note was updated in the same change.

## 3. Open design questions — owner decisions, not agent decisions

Each of these is a place where the conventions in this doc set propose something
the implemented code does not do. Per the roadmap's precedence rule, a conflict
about *what the software should do* is escalated, not resolved unilaterally.
They are recorded here so nobody implements one by assuming it was settled.

> **Status re-checked 2026-12-13.** `Q1` and `Q2` were settled on 2026-08-26
> and implemented by `DQT-05`; they are marked below so nobody re-opens them.
> `Q3` and `Q4` are **still open** and still need an owner. The section header
> used to imply all four were undecided, which was wrong in one direction and
> right in the other.

**Q1. Should `cleanse` stay on the `run()` call path? — DECIDED 2026-08-26,
implemented by `DQT-05`.**
The stronger philosophy won: separation of paths, not defence in depth.
`run()` has no cleansing stage at all, and the separation is **structural**
rather than a default — `tests/unit/test_architecture.py::TestProfilingCannotMutate`
fails on any cleansing import in `pipeline.py` or on a `cleanse` attribute on
`DQTPipeline`, and `tools/arch_audit.py` enforces the same rule in CI. Do not
re-open this; it is held by a test, not by a convention.

The original question, kept for the record:
`run()` called `self.cleanse(result)` unconditionally at stage 5; it reached a
pass-through. `DQT-03` addressed the danger with read-only enforcement and
`dry_run=True` by default. `CONVENTIONS-DQT.md` §1 proposes something stronger —
removing the call entirely in favour of separate `cleanse_plan()` /
`cleanse_apply()` entry points — on the grounds that a profiling run should not
be *structurally capable* of mutating what it profiles. These are two different
safety philosophies (defence in depth vs. separation of paths) and both are
defensible. **Not decided.**

**Q2. `plan`/`apply` with a `plan_id`, or `--dry-run`? — DECIDED 2026-08-26,
implemented by `DQT-05`.**
The stricter form won, and both exist: `cleanse_plan()` computes and persists a
plan against a `plan_id`, `cleanse_apply()` replays the reviewed plan rather
than recomputing it, and `revert()` undoes it from the persisted log.
`cleanse_apply` also refuses a plan whose fingerprint no longer matches the
data, so a stale plan cannot record before-values that no longer describe
what is there. `dry_run` survives on the deprecated `apply_cleansing`. Do not
re-open this.

The original question, kept for the record:
`DQT-03` shipped `dry_run`. `CONVENTIONS-DQT.md` §1 (S2) specifies a stricter
four-condition `apply` mode requiring a preceding plan run whose `plan_id` is
passed in. The stricter form is a superset; whether the extra ceremony is worth
it was an owner call.

**Q3. Is `DELETE` permitted as a cleansing primitive? — DECIDED 2026-12-21.**
Owner delegation («decide as the best software architect and data-quality
expert»; the full record lives in
`engineering-docs/data-quality-toolkit/docs/decisions/001`). `DELETE` stays,
for `deduplicate` only — logged with the whole row, guarded by `not_null_guard`,
revertible under the NEW-N staleness check, and reachable only through the
deliberate plan/apply sequence. **Quarantine (parity 1.7) is the default path
for rule-invalid rows**: set aside with evidence, nothing destroyed. The ban
proposal rested on `DELETE` being irreversible; since DQT-05/NEW-N it is not,
and banning it would change tested behaviour for no safety gain. Deduplication
is deletion by definition — quarantining duplicates moves the redundancy rather
than removing it. Do not re-open without new facts.

**Q4. Separate read and write connections? — STILL OPEN.**
No decision has landed. `sql/_connect.py` exposes a single `get_connection`;
there is no separately credentialed write connection. `DQT-03` enforces
read-only on that one connection instead (`mode=ro` on SQLite, a read-only
session on PostgreSQL, advisory plus a `RuntimeWarning` on SQL Server). The
two-connection proposal in `CONVENTIONS-DQT.md` §1 (S1) is stronger and is
still a proposal — which is why that section is marked as such.

Q3 is decided (2026-12-21 — see above). Until **Q4** is decided, the
corresponding text in `CONVENTIONS-DQT.md` §1 (the S1 two-connection proposal)
stays marked as a proposal, not as a requirement.

---

## 4. Not in v0.1 — and not by accident

Do not open these, and do not accept a change that quietly adds one:

- Service or performance monitoring — latency, CPU, wait stats, uptime.
- Masking, compliance tooling, or MDM / golden-record features.
- Pandas/DataFrame analysis as a first-class path.
- A third SQL dialect, until a `dqt/sql/dialects/` abstraction exists.
- New hard dependencies. Optional capability goes behind an extra.
- Merging DQT into the other ecosystem packages — explicitly rejected in the
  roadmap §2.3, because it would import DQT's open security debt into the one
  credible asset.
