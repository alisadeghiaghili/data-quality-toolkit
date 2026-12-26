"""The complete-feature acceptance suite's demo assets — one hand-derived world.

Everything the suite asserts traces back to this module's seed and manifest.
The derivations are written out in full (the repo's honesty gate: a test
that mirrors the implementation proves nothing), so a reader can check the
arithmetic by hand before trusting a green run.

Port of the 2026-12-15 scratch verification (58/58 checks) into the repo's
permanent acceptance facet — same numbers, same derivations, pytest-shaped.

**Time-invariance fix, 2026-12-26.** The original port seeded ``orders`` with
fixed December dates, and ``FRESHNESS(order_date, 7 day)`` — which the
manifest expects to PASS — compares them against *now*. The fixture was
therefore a time bomb: fresh on the day it was written, stale a week later,
and red on every run after that (it first failed on 2026-12-23, seven days
past the newest seeded date). The order dates are now anchored to the run
day, keeping the exact relative structure (offsets 0/-1/-2/-3 with the same
multiplicities), so the freshness verdict is the same at any hour of any
day. Everything else stays fixed on purpose, and each fixed date is
time-invariant by construction: ``daily_events`` feeds DATE_GAP, which walks
the column's own MIN..MAX span rather than now; ``customers.shipped_at``
feeds a NULL-presence condition; ``junk_events`` holds an unparseable value
whose finding names the value, not an age. The manifest's hand-derived
verdicts and evidence are unchanged.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

#: The run day the order dates are anchored to. Verdict-invariant by design:
#: the newest order is always today, so FRESHNESS(max_age=7) passes at any
#: hour — the anchor moves with the clock, the verdict does not.
_TODAY = datetime.now(UTC).date()


def _order_date(offset_days: int) -> str:
    """An order date *offset_days* before the run day, as ISO text."""
    return (_TODAY - timedelta(days=offset_days)).isoformat()


# ---------------------------------------------------------------------------
# The database seed
# ---------------------------------------------------------------------------

SEED_SQL = f"""
CREATE TABLE customers (
    id INTEGER PRIMARY KEY, name TEXT, email TEXT, status TEXT,
    balance REAL, shipped_at TEXT
);
INSERT INTO customers (id, name, email, status, balance, shipped_at) VALUES
    (1, 'ali',    'ali@example.com',    'active',   100.0,  NULL),
    (2, 'sara',   'sara@example.com',   'active',   250.0,  NULL),
    (3, 'reza',   NULL,                 'shipped',  500.0,  NULL),
    (4, 'ali',    'ali2@example.com',   'active',   900.0,  '2026-05-01'),
    (5, 'maryam', 'maryam@example.com', 'inactive', 1200.0, NULL),
    (6, 'reza2',  'not-an-email',       'active',   -50.0,  NULL),
    (7, 'hassan', 'hassan@example.com', 'shipped',  300.0,  '2026-05-02'),
    (8, 'mina',   'mina@example.com',   'active',   75.5,   NULL);

CREATE TABLE orders (
    id INTEGER PRIMARY KEY, customer_id INTEGER, amount REAL, order_date TEXT
);
INSERT INTO orders (id, customer_id, amount, order_date) VALUES
    (1, 1,  100.0, '{_order_date(1)}'),
    (2, 2,  250.0, '{_order_date(1)}'),
    (3, 99,  75.0, '{_order_date(0)}'),
    (4, 4,  300.0, '{_order_date(2)}'),
    (5, 5,  50.0,  '{_order_date(0)}'),
    (6, 6,  120.0, '{_order_date(3)}');

CREATE TABLE orders_snapshot (
    id INTEGER PRIMARY KEY, customer_id INTEGER, amount REAL, order_date TEXT
);
INSERT INTO orders_snapshot (id, customer_id, amount, order_date) VALUES
    (1, 1,  90.0, '{_order_date(1)}'),
    (2, 2, 250.0, '{_order_date(1)}'),
    (3, 99, 75.0, '{_order_date(0)}'),
    (4, 4, 300.0, '{_order_date(2)}'),
    (5, 5, 50.0,  '{_order_date(0)}'),
    (6, 6, 120.0, '{_order_date(3)}');

CREATE TABLE orders_missing (id INTEGER PRIMARY KEY, customer_id INTEGER);

CREATE TABLE daily_events (id INTEGER PRIMARY KEY, day TEXT);
INSERT INTO daily_events (id, day) VALUES
    (1, '2026-05-01'), (2, '2026-05-04'), (3, '2026-05-06'), (4, '2026-05-07'),
    (5, '2026-05-08'), (6, '2026-05-09'), (7, '2026-05-11'), (8, '2026-05-13'),
    (9, '2026-05-14'), (10, '2026-05-15');

CREATE TABLE empty_events (id INTEGER PRIMARY KEY, day TEXT);

CREATE TABLE null_days (id INTEGER PRIMARY KEY, day TEXT);
INSERT INTO null_days (id, day) VALUES (1, NULL), (2, NULL);

CREATE TABLE junk_events (id INTEGER PRIMARY KEY, day TEXT);
INSERT INTO junk_events (id, day) VALUES (1, 'not-a-date');
"""

# Hand-derived expectations for the seed, written before any run:
#
# customers (8 rows):
#   NOT NULL(email)            -> 1 (id 3 is NULL)
#   UNIQUE(name)               -> 1 duplicate pair ('ali' x2: ids 1, 4)
#   RANGE(balance,-100,1000)   -> 2 (id 5: 1200; id 6: -50)
#   REGEX(email)               -> 1 (id 6 'not-an-email'; id 3's NULL is
#                                  excluded by the predicate's guard)
#   UNIQUE_TOGETHER(st,name)   -> 1 ((active,ali) x2)
#   CONDITIONAL(shipped->date) -> 1 (id 3 shipped, shipped_at NULL)
#   NOT NULL(shipped_at) filter status='shipped' -> population {3,7} -> 1
# orders (6 rows, one orphan):
#   REFERENCE(customer_id->customers.id) -> 1 (orphan 99)
#   FOREIGN_KEY same                     -> 1 (orphan 99)
#   FRESHNESS(order_date, 7 day)         -> PASS (newest order is the run
#                                  day; age < 1 day < 7 at any hour — the
#                                  anchor moves, the verdict does not)
#   ROW_COUNT(1..10)                     -> PASS (6 rows)
#   SCHEMA_MATCH vs orders_snapshot      -> PASS (identical columns)
#   SCHEMA_MATCH vs orders_missing       -> FAIL (reference lacks 2 columns)
# reconciliation:
#   ROW_COUNT_MATCH 6 vs 6               -> PASS
#   AGG SUM: orders 895 vs snapshot 885 (id 1: 100 vs 90) -> diff 10
#       exact    -> FAIL
#       tol=10   -> PASS (inclusive boundary: 10 <= 10)
# daily_events (DATE_GAP, exclude_weekends):
#   span 2026-05-01..05-15 = 15 days; weekends 02,03,09,10 (4);
#   business days 11; present 10 (9 business + Sat 09);
#   present-business 9 -> missing 2 -> {2026-05-05, 2026-05-12}.
# honesty paths:
#   DATE_GAP(empty_events)    -> finding "no date values", not a crash
#   DATE_GAP(null_days)       -> finding (all NULL)
#   FRESHNESS(junk 'not-a-date') -> error issue naming the value
# features:
#   thresholds warn_at=1 fail_at=5 on NOT NULL(email) count=1 -> WARN tier
#   enabled: false rule -> skipped, zero-target summary row


# ---------------------------------------------------------------------------
# The rule files
# ---------------------------------------------------------------------------

DEMO_RULES_YAML = """\
rules:
  # ---- column-level family (5 expressions) ----
  - name: email_not_null
    dimension: completeness
    severity: error
    scope: {table_pattern: "customers", column_pattern: "email"}
    expression: NOT NULL
    params: {}
  - name: name_unique
    dimension: uniqueness
    severity: error
    scope: {table_pattern: "customers", column_pattern: "name"}
    expression: UNIQUE
    params: {}
  - name: balance_range
    dimension: validity
    severity: error
    scope: {table_pattern: "customers", column_pattern: "balance"}
    expression: RANGE
    params: {min: -100, max: 1000}
  - name: email_regex
    dimension: validity
    severity: error
    scope: {table_pattern: "customers", column_pattern: "email"}
    expression: REGEX
    params: {pattern: "^[^@]+@[^@]+\\\\.[^@]+$", sample_rows: true}
  - name: order_customer_ref
    dimension: referential_integrity
    severity: critical
    scope: {table_pattern: "orders", column_pattern: "customer_id"}
    expression: REFERENCE
    params: {references_table: "customers", references_columns: ["id"]}

  # ---- table-level family (7 expressions) ----
  - name: customer_status_name_combo
    dimension: uniqueness
    severity: error
    scope: {table_pattern: "customers"}
    expression: UNIQUE_TOGETHER
    params: {columns: ["status", "name"]}
  - name: orders_fk
    dimension: referential_integrity
    severity: critical
    scope: {table_pattern: "orders"}
    expression: FOREIGN_KEY
    params:
      columns: ["customer_id"]
      references_table: "customers"
      references_columns: ["id"]
  - name: shipping_when_shipped
    dimension: completeness
    severity: error
    scope: {table_pattern: "customers"}
    expression: CONDITIONAL_NOT_NULL
    params: {when_column: "status", when_equals: "shipped", then_column: "shipped_at"}
  - name: freshness_orders
    dimension: timeliness
    severity: error
    scope: {table_pattern: "orders"}
    expression: FRESHNESS
    params: {column: "order_date", max_age: 7, unit: "day"}
  - name: orders_volume
    dimension: completeness
    severity: error
    scope: {table_pattern: "orders"}
    expression: ROW_COUNT
    params: {min: 1, max: 10}
  - name: schema_match_orders_snapshot
    dimension: consistency
    severity: error
    scope: {table_pattern: "orders"}
    expression: SCHEMA_MATCH
    params: {reference_table: "orders_snapshot"}
  - name: schema_match_orders_missing
    dimension: consistency
    severity: error
    scope: {table_pattern: "orders"}
    expression: SCHEMA_MATCH
    params: {reference_table: "orders_missing"}
  - name: daily_coverage
    dimension: timeliness
    severity: error
    scope: {table_pattern: "daily_events"}
    expression: DATE_GAP
    params: {column: "day", exclude_weekends: true}
  - name: coverage_empty_events
    dimension: timeliness
    severity: error
    scope: {table_pattern: "empty_events"}
    expression: DATE_GAP
    params: {column: "day"}
  - name: coverage_null_days
    dimension: timeliness
    severity: error
    scope: {table_pattern: "null_days"}
    expression: DATE_GAP
    params: {column: "day"}
  - name: freshness_junk_events
    dimension: timeliness
    severity: error
    scope: {table_pattern: "junk_events"}
    expression: FRESHNESS
    params: {column: "day", max_age: 1, unit: "day"}

  # ---- reconciliation pair (2 expressions) ----
  - name: orders_rowcount_match
    dimension: consistency
    severity: critical
    scope: {table_pattern: "orders"}
    expression: ROW_COUNT_MATCH
    params: {reference_table: "orders_snapshot"}
  - name: orders_sum_exact
    dimension: consistency
    severity: critical
    scope: {table_pattern: "orders"}
    expression: AGGREGATE_MATCH
    params: {reference_table: "orders_snapshot", column: "amount", aggregate: "SUM"}
  - name: orders_sum_tolerant
    dimension: consistency
    severity: critical
    scope: {table_pattern: "orders"}
    expression: AGGREGATE_MATCH
    params: {reference_table: "orders_snapshot", column: "amount", aggregate: "SUM", tolerance: 10}

  # ---- rule features: thresholds, filter, enabled ----
  - name: email_null_ladder
    dimension: completeness
    severity: error
    scope: {table_pattern: "customers", column_pattern: "email"}
    expression: NOT NULL
    params: {}
    thresholds: {warn_at: 1, fail_at: 5}
  - name: shipped_missing_date
    dimension: completeness
    severity: warning
    scope: {table_pattern: "customers", column_pattern: "shipped_at"}
    expression: NOT NULL
    params: {}
    filter: {column: "status", op: "equals", value: "shipped"}
  - name: retired_rule
    dimension: completeness
    severity: error
    scope: {table_pattern: "customers", column_pattern: "name"}
    expression: NOT NULL
    params: {}
    enabled: false
"""

# The passing subset — `dqt check` over these exits 0.
CLEAN_RULES_YAML = """\
rules:
  - name: freshness_orders
    dimension: timeliness
    severity: error
    scope: {table_pattern: "orders"}
    expression: FRESHNESS
    params: {column: "order_date", max_age: 7, unit: "day"}
  - name: orders_volume
    dimension: completeness
    severity: error
    scope: {table_pattern: "orders"}
    expression: ROW_COUNT
    params: {min: 1, max: 10}
  - name: schema_match_orders_snapshot
    dimension: consistency
    severity: error
    scope: {table_pattern: "orders"}
    expression: SCHEMA_MATCH
    params: {reference_table: "orders_snapshot"}
  - name: orders_rowcount_match
    dimension: consistency
    severity: critical
    scope: {table_pattern: "orders"}
    expression: ROW_COUNT_MATCH
    params: {reference_table: "orders_snapshot"}
  - name: orders_sum_tolerant
    dimension: consistency
    severity: critical
    scope: {table_pattern: "orders"}
    expression: AGGREGATE_MATCH
    params: {reference_table: "orders_snapshot", column: "amount", aggregate: "SUM", tolerance: 10}
"""

# NEW-Q's contract: an out-of-set dimension exits 3, naming the file.
BAD_DIMENSION_YAML = """\
rules:
  - name: bad_dim
    dimension: accuracy
    severity: error
    scope: {table_pattern: "customers"}
    expression: NOT NULL
    params: {}
"""

# The semantic validator's three finding classes in one file:
# a duplicated NAME (dup_name_a twice), duplicated RULES (dup_rule_1/2 and
# conflict_lo share expression+scope+params -> three pairwise duplicates),
# and CONFLICTING ranges (conflict_hi 2000..3000 vs the 0..100 trio ->
# three pairwise conflicts). Seven findings total, hand-counted.
BAD_SEMANTICS_YAML = """\
rules:
  - name: dup_name_a
    dimension: completeness
    severity: error
    scope: {table_pattern: "customers", column_pattern: "email"}
    expression: NOT NULL
    params: {}
  - name: dup_name_a
    dimension: validity
    severity: error
    scope: {table_pattern: "customers", column_pattern: "balance"}
    expression: NOT NULL
    params: {}
  - name: dup_rule_1
    dimension: validity
    severity: error
    scope: {table_pattern: "customers", column_pattern: "balance"}
    expression: RANGE
    params: {min: 0, max: 100}
  - name: dup_rule_2
    dimension: validity
    severity: error
    scope: {table_pattern: "customers", column_pattern: "balance"}
    expression: RANGE
    params: {min: 0, max: 100}
  - name: conflict_lo
    dimension: validity
    severity: error
    scope: {table_pattern: "customers", column_pattern: "balance"}
    expression: RANGE
    params: {min: 0, max: 100}
  - name: conflict_hi
    dimension: validity
    severity: error
    scope: {table_pattern: "customers", column_pattern: "balance"}
    expression: RANGE
    params: {min: 2000, max: 3000}
"""

# The pipeline config the profile runs carry: rules + monitoring. The
# {rules_path} placeholder is filled by the fixture with the assets dir.
PIPELINE_CONFIG_YAML = """\
connection_id: cli
rule_files:
  - {rules_path}
monitoring:
  max_score_drop: 0.05
"""

# ---------------------------------------------------------------------------
# The manifest — every expectation, hand-derived (see the derivations above)
# ---------------------------------------------------------------------------

MANIFEST: dict[str, object] = {
    "fail": [
        "email_not_null",
        "name_unique",
        "balance_range",
        "email_regex",
        "order_customer_ref",
        "customer_status_name_combo",
        "orders_fk",
        "shipping_when_shipped",
        "schema_match_orders_missing",
        "daily_coverage",
        "coverage_empty_events",
        "coverage_null_days",
        "freshness_junk_events",
        "orders_sum_exact",
        "shipped_missing_date",
    ],
    "warn": ["email_null_ladder"],
    "pass": [
        "freshness_orders",
        "orders_volume",
        "schema_match_orders_snapshot",
        "orders_rowcount_match",
        "orders_sum_tolerant",
    ],
    "skipped": ["retired_rule"],
    "evidence": {
        "daily_coverage": {
            "missing_business_days": 2,
            "missing_preview": ["2026-05-05", "2026-05-12"],
        },
        "email_null_ladder": {"threshold_tier": "warn", "severity": "warning"},
        "email_regex": {"has_sample_rows": True},
        "coverage_empty_events": {"message_contains": "no date values"},
        "freshness_junk_events": {"message_contains": "not-a-date", "severity": "error"},
    },
}
