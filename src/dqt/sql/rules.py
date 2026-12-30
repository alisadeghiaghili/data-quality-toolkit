"""
dqt.sql.rules
=============

SQL-based rule evaluation engine for DQT.

This module evaluates declarative data-quality rules (loaded from YAML/JSON
via :mod:`dqt.common.config_loader`) against a live database using SQL queries.
All evaluation is read-only; no data is modified.

Supported expressions
---------------------

+---------------------+-----------------------------------------------------------+
| Expression          | Checks                                                    |
+=====================+============================================================
| ``NOT NULL``        | No NULL values in column (completeness / validity).       |
+---------------------+-----------------------------------------------------------+
| ``UNIQUE``          | All values in column are distinct (uniqueness).           |
+---------------------+-----------------------------------------------------------+
| ``range``           | Values fall within [min, max] (validity).                 |
|                     | Requires ``params.min`` and/or ``params.max``.            |
+---------------------+-----------------------------------------------------------+
| ``regex``           | Values match a regular expression (validity).             |
|                     | Requires ``params.pattern``.                              |
|                     | Each dialect owns how it matches: SQLite registers a      |
|                     | Python ``re``-backed ``REGEXP`` function, PostgreSQL uses |
|                     | its native ``~``, and SQL Server matches natively when a  |
|                     | probe verifies ``REGEXP_LIKE`` in the exact compiled      |
|                     | shape; otherwise it refuses by name — never a false       |
|                     | result.                                                   |
+---------------------+-----------------------------------------------------------+
| ``STRING_LENGTH``   | Character length within [min, max] (validity).            |
|                     | Requires ``params.min`` and/or ``params.max``.            |
+---------------------+-----------------------------------------------------------+
| ``WHITESPACE``      | Values failing a whitespace mode (validity).              |
|                     | Requires ``params.mode``.                                 |
+---------------------+-----------------------------------------------------------+
| ``AGGREGATE_RANGE`` | Aggregate within [min, max] (validity).                   |
|                     | Requires ``params.func`` (AVG/SUM/MIN/MAX) and            |
|                     | ``params.min`` and/or ``params.max``.                     |
+---------------------+-----------------------------------------------------------+
| ``MONOTONIC``       | Order versus ``params.order_by`` (consistency).           |
|                     | Requires ``params.direction``.                            |
+---------------------+-----------------------------------------------------------+
| ``COLUMN_ORDER``    | One row's two columns compared: ``left <op> right``.      |
|                     | Requires ``params.left_column``, ``params.op`` and        |
|                     | ``params.right_column``; NULLs are not violations.        |
+---------------------+-----------------------------------------------------------+
| ``TEMPORAL_WINDOW`` | Child event within a parent window.                       |
|                     | Requires ``params.parent_table``, ``event_column`` and    |
|                     | ``join_keys``, plus at least one of                       |
|                     | ``start_column``/``end_column``; a NULL upper bound       |
|                     | is an open interval; orphans are excluded.                |
+---------------------+-----------------------------------------------------------+
| ``PARENT_COVERAGE`` | Every parent row has enough children.                     |
|                     | Requires ``params.child_table`` and ``join_keys``;        |
|                     | ``min_children`` (default 1) is bound, never text.        |
+---------------------+-----------------------------------------------------------+
| ``SCHEMA_SPEC``     | Table matches its declared column spec.                   |
|                     | Requires ``params.expected_columns``; zero queries.       |
+---------------------+-----------------------------------------------------------+
| ``KEY_DIFF``        | Two tables compared key by key, in SQL.                   |
|                     | Requires ``params.key_columns`` and                       |
|                     | ``reference_table``; counts keys missing in               |
|                     | target, extra in target, and value mismatches,            |
|                     | with a duplicate-key guard.                               |
+---------------------+-----------------------------------------------------------+

The closed set is twenty-three expressions. The table above lists the
column-level family; ``UNIQUE_TOGETHER``, ``FOREIGN_KEY``,
``CONDITIONAL_NOT_NULL``, ``FRESHNESS``, ``ROW_COUNT``, ``SCHEMA_MATCH``,
``DATE_GAP``, ``TEMPORAL_WINDOW``, ``PARENT_COVERAGE``,
``SCHEMA_SPEC`` and ``KEY_DIFF`` are table-level (one target per table).
``SCHEMA_SPEC`` (added 2026-12-30, parity DQT-07) compares the discovered
columns against ``params.expected_columns`` with zero queries, the shape
``SCHEMA_MATCH`` established. ``KEY_DIFF`` (added 2026-12-30, parity
DQT-10) compares two tables key by key: ``params.key_columns`` (checked
against the target) and ``params.reference_table``, counting keys missing
in target, extra in target, and value mismatches over ``compare_columns``
in at most two set-based queries, with a duplicate-key guard. The parity
DQT-06 pair join the target against a second table discovered by name:
``TEMPORAL_WINDOW`` asserts a child's ``event_column`` falls within the
parent's ``[start_column, end_column]`` window -- either bound optional, a
NULL upper bound an open interval, orphans excluded because
``FOREIGN_KEY`` owns them -- and ``PARENT_COVERAGE`` asserts every parent
row has at least ``min_children`` matching child rows.
``ROW_COUNT_MATCH`` / ``AGGREGATE_MATCH``
reconcile a table against a reference table with an explicit tolerance:
``params.reference_table`` (required) and ``reference_schema`` (optional)
name the reference; ``AGGREGATE_MATCH`` additionally requires ``column``
and ``aggregate`` from the closed set SUM/AVG/MIN/MAX/COUNT, while
``SCHEMA_MATCH`` compares the two tables' discovered column metadata with
no query at all. The reconciliation pair accepts ``tolerance`` (absolute)
and ``tolerance_percent`` (of the reference value); absent, the comparison
is exact. ``FRESHNESS`` requires ``column``, ``max_age`` and ``unit``
(minute/hour/day); ``ROW_COUNT`` requires ``min`` and/or ``max``.
``DATE_GAP`` requires ``column`` and walks the span between its MIN and
MAX for missing business days: ``params.exclude_weekends`` (bool) and
``params.exclude_dates`` (a bounded list of strict ISO-8601 days) remove
days from the count. It is the one table-level check whose verdict is
computed from a bounded rows fetch rather than an aggregate row, and the
one whose percent thresholds have a denominator — the business days in
the span.

Engine architecture
-------------------

:func:`apply_rules` is the single public entry point.  It:

1. Iterates over supplied :class:`~dqt.common.models.RuleConfig` objects.
2. Resolves which (schema, table, column) combinations match each rule's scope
   using glob pattern matching.
3. For each match, calls the appropriate SQL evaluator.
4. Converts failures into :class:`~dqt.common.models.DQIssue` objects and
   wraps per-rule summaries into :class:`~dqt.common.models.RuleRunResult`.

Example::

    from dqt.common.models import ConnectionConfig, DQPipelineConfig
    from dqt.common.config_loader import load_rules
    from dqt.sql.rules import apply_rules
    from dqt.sql.schema_discovery import discover_schema
    from dqt.sql.profiling import SqlProfiler

    conn_cfg = ConnectionConfig(id="dev", dsn="sqlite:///dev.db")
    rules = load_rules("examples/rules/base_rules.yaml")
    tables = discover_schema(conn_cfg)
    issues, summaries = apply_rules(
        run_id="run-001",
        connection_config=conn_cfg,
        rules=rules,
        discovered_tables=tables,
    )
"""

from __future__ import annotations

import fnmatch
import math
import re
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from dqt.common.models import (
    ConnectionConfig,
    DQDimension,
    DQIssue,
    IssueSeverity,
    RuleConfig,
    RuleFilter,
    RuleRunResult,
    RuleThresholds,
)
from dqt.exceptions import RuleEvaluationError
from dqt.sql._coded_missing import checked_sentinels, coded_missing_predicate
from dqt.sql._column_order import checked_operator, column_order_condition
from dqt.sql._connect import get_connection, get_dialect_for
from dqt.sql._string_hygiene import (
    checked_length_bounds,
    string_length_condition,
    whitespace_condition,
)
from dqt.sql.dialects.base import Dialect
from dqt.sql.knowledge import reference_set_from_params, unmatched_count_fragment
from dqt.sql.schema_discovery import DiscoveredTable

# ---------------------------------------------------------------------------
# Internal: SQLite REGEXP support
# ---------------------------------------------------------------------------

# SQLite ships no REGEXP implementation of its own: the ``REGEXP`` operator
# is only usable if a two-argument function named ``REGEXP`` is registered
# on the connection (https://www.sqlite.org/lang_expr.html#the_like_glob_regexp_and_match_operators).
# Without this registration every ``regex`` rule fails with
# ``sqlite3.OperationalError: no such function: REGEXP`` on every column it
# targets, which is exactly the defect `DQT-04` fixes.

# Upper bound on pattern length accepted for compilation. This is not a
# performance-tuning knob so much as a config-sanity guard: a rule file is
# trusted input in this project (there is no raw-SQL rule type, and rule
# files are not accepted from untrusted users), but a many-kilobyte
# "pattern" is never an intentional regex and is far more likely to be a
# copy-paste accident (e.g. an entire file pasted into params.pattern) that
# is cheaper to reject up front than to hand to ``re.compile``.
_REGEX_PATTERN_MAX_LENGTH = 1000

# Bounds the compiled-pattern cache so a rule file with many distinct (or
# templated/generated) regex patterns cannot grow this process-lifetime
# cache without limit. 256 comfortably covers realistic rule files (DQT's
# own example rule files define a handful of regex rules total) while
# capping worst-case memory to a small, fixed number of compiled patterns.
_REGEX_CACHE_MAXSIZE = 256


# ---------------------------------------------------------------------------
# Internal: DB connection helper
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Internal: scope matching
# ---------------------------------------------------------------------------


def _matches_scope(
    table: DiscoveredTable,
    column_name: str | None,
    rule: RuleConfig,
) -> bool:
    """Return True if (table, column) falls within *rule*'s scope.

    Glob patterns are applied case-insensitively.  An absent (``None``) pattern
    means "match all".

    Args:
        table: Discovered table candidate.
        column_name: Column name candidate, or ``None`` for table-level rules.
        rule: The rule whose scope to check.

    Returns:
        ``True`` if the candidate matches the scope; ``False`` otherwise.

    Example::

        rule = RuleConfig(
            name="r", dimension="completeness", severity="error",
            scope=RuleScope(table_pattern="order*", column_pattern="id"),
            expression="NOT NULL",
        )
        assert _matches_scope(table, "id", rule) is True
    """
    scope = rule.scope
    if scope.schema_pattern and not fnmatch.fnmatch(
        (table.schema_name or "").lower(), scope.schema_pattern.lower()
    ):
        return False
    if scope.table_pattern and not fnmatch.fnmatch(
        table.table_name.lower(), scope.table_pattern.lower()
    ):
        return False
    return not (
        column_name is not None
        and scope.column_pattern
        and not fnmatch.fnmatch(column_name.lower(), scope.column_pattern.lower())
    )


# ---------------------------------------------------------------------------
# Internal: compiled checks
# ---------------------------------------------------------------------------
#
# A check compiles to aggregate *expressions* rather than to a statement, so
# that checks against the same table can be concatenated into one SELECT and
# read back from one row. `AGENTS.md` "Performance rules" asks for exactly that: a table
# is scanned once, not once per rule.
#
# The invariant that makes it safe: a fragment riding a *shared* statement
# never carries a WHERE. A predicate belonging to one rule would silently
# filter the rows every other rule in the batch counted, so every per-rule
# condition in a shared batch lives inside a CASE. Checks that own their
# statement -- the reconciliation pair and, since the NEW-P fix (2026-12-15),
# ``UNIQUE_TOGETHER`` and ``FOREIGN_KEY`` -- compile to a one-row derived
# table in the FROM clause and may carry their own WHERE there: it filters
# only their own aggregates, never a neighbour's.


#: Turns one check's slice of a result row into the issues it implies.
_Decoder = Callable[[Sequence[Any]], list[DQIssue]]


@dataclass(frozen=True, slots=True)
class _RowsFetch:
    """A bounded row read whose rows a check's verdict is computed from.

    ``DATE_GAP`` (parity 1.3b) is the first check whose verdict comes from
    rows rather than from an aggregate row: the exclusion algebra needs the
    day *set*, and the set arrives by one bounded statement (the dialect's
    own DISTINCT-with-limit composition). The statement is built at compile
    time from dialect-owned fragments and carries no bound literals; the
    verdict callable receives the fetched rows and returns the issues.

    Attributes:
        statement: The complete SQL to execute, as composed by the dialect.
        verdict: Turns the fetched rows (one value per row) into issues.

    Example:
        fetch = _RowsFetch('SELECT DISTINCT "d" FROM "t" LIMIT 5', some_verdict)
    """

    statement: str
    verdict: Callable[[Sequence[Any]], list[DQIssue]]


def _rows_only_decode(values: Sequence[Any]) -> list[DQIssue]:
    """The degenerate aggregate decode a rows-fetch check carries.

    A ``DATE_GAP`` check contributes no aggregates: its verdict comes from
    its rows fetch, which ``_decode_group`` runs and hands to the fetch's
    own verdict callable. The sentinel exists so the check still satisfies
    the decoder contract without faking an aggregate row.

    Args:
        values: The check's (empty) slice of an aggregate row.

    Returns:
        Always empty — the rows fetch replaces it.

    Example:
        assert _rows_only_decode(()) == []
    """
    return []


@dataclass(frozen=True, slots=True)
class _SegmentedPlan:
    """The two bounded statements a segmented (``group_by``) check runs.

    A segmented check (parity DQT-08) evaluates one count-based rule per
    group. Rather than one query per group — which would make the cost grow
    with group cardinality — it runs two statements, both built from the one
    grouped subquery and both constant in cardinality: a summary that answers
    the totals in a single row, and a bounded fetch of the worst
    ``MAX_GROUP_EVIDENCE`` failing groups. The group set is never materialised
    on the client.

    Attributes:
        summary_statement: The one-row totals — total_groups, failing_groups,
            total_violations, total_rows.
        top_groups_statement: The bounded worst-groups fetch, through the
            dialect's own ``limited_select_sql``.
        binds: The bind values, shared by both statements: each embeds the
            grouped subquery, so the violation predicate's binds and the row
            filter's binds ride both.
        group_columns: The segmentation column names, raw, for the evidence
            keys.

    Example:
        plan = _SegmentedPlan("SELECT ...", "SELECT ... LIMIT 10", (), ("branch_id",))
    """

    summary_statement: str
    top_groups_statement: str
    binds: tuple[Any, ...]
    group_columns: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _PairFetchPlan:
    """The two per-side queries a grouped or cross-connection reconciliation runs.

    A reconciliation with ``group_by``, or whose reference side lives on a
    second connection, cannot be one CROSS JOIN: the two sides are queried
    separately — each on its own connection, in its own dialect — and compared
    in Python on ``Decimal``. This plan carries both statements and everything
    the comparison needs (parity DQT-09).

    Attributes:
        source_statement: The source side's aggregate (scalar or grouped).
        source_binds: Its bind values.
        reference_statement: The reference side's aggregate.
        reference_binds: Its bind values.
        reference_config: The reference connection, or None for the run's own.
        group_columns: The segmentation columns, raw, for the evidence keys.
        grouped: Whether this is a grouped reconciliation.
        column: The reconciled column, or None for ROW_COUNT_MATCH.
        aggregate: The aggregate, or "" for ROW_COUNT_MATCH.
        expression: The expression keyword, for the message.
        measure_label: The human label of the measure.
        reference_name: The reference table's name, for message and evidence.
        tolerance: The absolute tolerance, or None.
        tolerance_percent: The percent tolerance, or None.

    Example:
        plan = _PairFetchPlan("SELECT ...", (), "SELECT ...", (), None, ("currency",), True, …)
    """

    source_statement: str
    source_binds: tuple[Any, ...]
    reference_statement: str
    reference_binds: tuple[Any, ...]
    reference_config: ConnectionConfig | None
    group_columns: tuple[str, ...]
    grouped: bool
    column: str | None
    aggregate: str
    expression: str
    measure_label: str
    reference_name: str
    tolerance: float | None
    tolerance_percent: float | None


def _segmented_decode_guard(values: Sequence[Any]) -> list[DQIssue]:
    """The decode a segmented check carries — and never runs.

    A segmented check is run by :func:`_run_segmented_check`, which
    :func:`apply_rules` calls directly; it never enters the shared-aggregate
    path that calls ``decode``. The guard exists so that if a segmented check
    ever did reach that path, it would raise rather than silently report
    nothing — the NEW-Q rule applied to the engine's own wiring.

    Args:
        values: Never read.

    Returns:
        Never returns.

    Raises:
        RuleEvaluationError: Always.

    Example:
        with pytest.raises(RuleEvaluationError):
            _segmented_decode_guard(())
    """
    raise RuleEvaluationError(
        "internal: a segmented check is run by _run_segmented_check, not by "
        "the aggregate decode path."
    )


@dataclass(frozen=True, slots=True)
class _CompiledCheck:
    """One rule against one column, ready to be run with others.

    Attributes:
        rule_index: Position of the owning rule, so verdicts can be
            attributed back to it after the work is regrouped by table.
        table: The table the check reads, kept so a failed retry can name
            what it was checking.
        column_name: The column the check reads, kept for the same reason.
        from_clause: The already-quoted table reference this check reads,
            including any join it needs. Checks sharing a from_clause share
            a query.
        expressions: The aggregates this check contributes, in order.
        binds: Values for the placeholders in *expressions* — the SELECT
            list's, which the statement text places ahead of the FROM
            clause's. The filter's value lives in *filter_binds*, not here:
            it has one placeholder in the shared FROM, whatever number of
            checks read through it.
        decode: Turns the values those expressions produced into issues.
        sample_statement: A bounded row-read run when the check fails and
            the rule asked for samples (``params.sample_rows``), or None.
        sample_binds: Values for the placeholders in *sample_statement* —
            there the order is the reverse: the derived table's FROM comes
            before the condition's WHERE.
        filter_binds: The row filter's value, or empty. Part of the group
            key beside *from_clause*: two rules whose filters hold different
            values produce identical from_clause text but are different
            populations, and one placeholder can hold only one value.
        rows_fetch: A bounded row read whose rows the verdict is computed
            from (``DATE_GAP``), or None for aggregate checks. When set,
            the aggregate fields above are degenerate: the check
            contributes no expressions and its decode returns nothing —
            ``_decode_group`` runs the fetch instead and keeps its verdict.
        segmented: The two-statement plan a ``group_by`` check runs (parity
            DQT-08), or None for an ordinary check. A segmented check
            contributes no expressions and its decode is a guard that raises
            if reached: :func:`apply_rules` pulls it out of the shared-scan
            grouping and runs it with :func:`_run_segmented_check`.
        pair_fetch: The two per-side queries a grouped or cross-connection
            reconciliation runs (parity DQT-09), or None. Like a segmented
            check it contributes no expressions and is run apart from the
            shared-scan grouping, by :func:`_run_pair_fetch`.

    Example:
        check = _compile_check(run_id, rule, 0, table, "email", dialect, discovered)
    """

    rule_index: int
    table: DiscoveredTable
    column_name: str | None
    from_clause: str
    expressions: tuple[str, ...]
    binds: tuple[Any, ...]
    decode: _Decoder
    sample_statement: str | None = None
    sample_binds: tuple[Any, ...] = ()
    filter_binds: tuple[Any, ...] = ()
    rows_fetch: _RowsFetch | None = None
    segmented: _SegmentedPlan | None = None
    pair_fetch: _PairFetchPlan | None = None


def _fragment_not_null(
    quoted_column: str, sentinels: tuple[Any, ...], dialect: Dialect
) -> tuple[tuple[str, ...], tuple[Any, ...]]:
    """Return the aggregates counting rows and missing values for a column.

    Without sentinels the pair is the one DQT has always compiled --
    ``COUNT(*)`` beside ``COUNT(*) - COUNT(col)``, byte-identical. With
    coded sentinels (parity DQT-02) the second aggregate counts every row
    the shared predicate names: NULLs and coded values alike, in the same
    single pass, with the values bound.

    Args:
        quoted_column: An already-quoted column reference.
        sentinels: Validated coded-missing values; empty means NULLs only.
        dialect: Dialect supplying the placeholder syntax.

    Returns:
        The expressions and their binds.

    Example:
        expressions, binds = _fragment_not_null('"email"', (), dialect)
    """
    if not sentinels:
        return ((_COUNT_STAR_SQL, f"{_COUNT_STAR_SQL} - COUNT({quoted_column})"), ())
    predicate, sentinel_binds = coded_missing_predicate(quoted_column, sentinels, dialect)
    return (
        (_COUNT_STAR_SQL, f"SUM(CASE WHEN {predicate} THEN 1 ELSE 0 END)"),
        sentinel_binds,
    )


def _fragment_unique(
    quoted_column: str, dialect: Dialect, *, approximate: bool
) -> tuple[tuple[str, ...], tuple[Any, ...], bool]:
    """Return the aggregates counting non-NULL values and duplicates.

    ``COUNT(col)`` counts non-NULL values and ``COUNT(DISTINCT col)`` counts
    the values that exist, so the difference is how many rows duplicate some
    other row -- what the old ``GROUP BY`` subquery summed, in one pass.

    ``COUNT(DISTINCT ...)`` has to hold every distinct value it has seen, so
    on a high-cardinality column it is the one operation here that can cost
    real memory on the server. A caller may opt into an estimate per rule;
    whether that is acceptable is a property of the check, not of the run.

    Args:
        quoted_column: An already-quoted column reference.
        dialect: Dialect that may offer an estimating distinct count.
        approximate: Whether the rule asked for an estimate.

    Returns:
        The expressions, their binds, and whether an estimate was used --
        an estimate and an exact count are different claims, and a report
        must not render them alike.

    Example:
        expressions, binds, estimated = _fragment_unique(
            '"email"', dialect, approximate=False
        )
    """
    distinct_expression = None
    if approximate:
        distinct_expression = dialect.approximate_distinct_expression(quoted_column)
    used_approximation = distinct_expression is not None
    if distinct_expression is None:
        distinct_expression = f"COUNT(DISTINCT {quoted_column})"

    return (
        (f"COUNT({quoted_column})", f"COUNT({quoted_column}) - {distinct_expression}"),
        (),
        used_approximation,
    )


def _fragment_range(
    quoted_column: str,
    dialect: Dialect,
    min_val: float | None,
    max_val: float | None,
) -> tuple[tuple[str, ...], tuple[Any, ...]]:
    """Return the aggregates counting rows outside ``[min_val, max_val]``.

    The bounds are always bound as DBAPI parameters, never interpolated:
    ``DQT-02`` established that a rule literal comes from a file a person
    edits.

    Args:
        quoted_column: An already-quoted column reference.
        dialect: Dialect supplying the bind placeholder.
        min_val: Inclusive lower bound, or None.
        max_val: Inclusive upper bound, or None.

    Returns:
        The expressions and their binds.

    Raises:
        ValueError: If both bounds are None, which would describe no range
            at all.

    Example:
        expressions, binds = _fragment_range('"age"', dialect, 0, 120)
    """
    condition, bind_params = _range_condition(quoted_column, dialect, min_val, max_val)

    # SUM(CASE ...) is the portable filtered count: FILTER (WHERE ...) is
    # standard, and SQL Server does not have it.
    return ((_COUNT_STAR_SQL, f"SUM(CASE WHEN {condition} THEN 1 ELSE 0 END)"), bind_params)


def _range_condition(
    quoted_column: str,
    dialect: Dialect,
    min_val: float | None,
    max_val: float | None,
) -> tuple[str, tuple[Any, ...]]:
    """The predicate (and its binds) selecting rows outside the bounds.

    Shared by the aggregate fragment and the sample read, so the sampled
    rows and the counted rows are the same rows by construction: a NULL is
    not a violation on either side (it is not applicable, not invalid —
    the reading the reference rule takes too).

    Args:
        quoted_column: An already-quoted column reference.
        dialect: Dialect supplying the bind placeholder.
        min_val: Inclusive lower bound, or None.
        max_val: Inclusive upper bound, or None.

    Returns:
        The predicate body (without WHERE) and its bind values.

    Raises:
        RuleEvaluationError: If both bounds are None.

    Example:
        condition, binds = _range_condition('"age"', dialect, 0, 120)
    """
    if min_val is None and max_val is None:
        raise RuleEvaluationError("range rule requires at least one of params.min or params.max.")

    placeholder = dialect.parameter_placeholder
    if min_val is not None and max_val is not None:
        return (
            f"{quoted_column} IS NOT NULL AND "
            f"({quoted_column} < {placeholder} OR {quoted_column} > {placeholder})",
            (min_val, max_val),
        )
    if min_val is not None:
        return (
            f"{quoted_column} IS NOT NULL AND {quoted_column} < {placeholder}",
            (min_val,),
        )
    return (
        f"{quoted_column} IS NOT NULL AND {quoted_column} > {placeholder}",
        (max_val,),
    )


def _fragment_regex(
    quoted_column: str,
    dialect: Dialect,
    pattern: str,
    connection_config: ConnectionConfig | None = None,
) -> tuple[tuple[str, ...], tuple[Any, ...]]:
    """Return the aggregates counting values that fail *pattern*.

    The dialect owns pattern validation where its engine allows: SQLite
    compiles the pattern in Python before any query runs, so a malformed
    pattern surfaces as a configuration error rather than as a driver
    error mid-scan — and, far worse, a caller never receives a row count
    computed against a pattern that failed to compile. PostgreSQL, and
    SQL Server's ``REGEXP_LIKE`` when the capability probe verifies it,
    leave syntax to the server: a Python-side guess would reject patterns
    those engines accept.

    Args:
        quoted_column: An already-quoted column reference.
        dialect: Dialect owning the match predicate.
        pattern: Regular expression source, bound as a parameter.
        connection_config: The DSN the check will run against, passed
            through to the dialect so a capability-probed engine (SQL
            Server) can verify what the server can do. Optional: the
            dialects that always match natively ignore it.

    Returns:
        The expressions and their binds.

    Raises:
        ValueError: If the dialect cannot evaluate a regular expression at
            all, or if *pattern* is not a valid, length-bounded one.

    Example:
        expressions, binds = _fragment_regex('"email"', dialect, r"^[^@]+@")
    """
    # The predicate carries its own IS NOT NULL guard: whether a NULL can
    # reach the match operator is the dialect's business, and a second guard
    # here would duplicate it and invite the two to drift.
    predicate = dialect.regex_not_matching_predicate(quoted_column, pattern, connection_config)
    return ((_COUNT_STAR_SQL, f"SUM(CASE WHEN {predicate} THEN 1 ELSE 0 END)"), (pattern,))


def _fragment_string_length(
    quoted_column: str,
    dialect: Dialect,
    min_val: int | None,
    max_val: int | None,
) -> tuple[tuple[str, ...], tuple[Any, ...]]:
    """Return the aggregates counting values outside the length bounds.

    The predicate is the shared hygiene one, so the count, the sample and
    any quarantine move name the same rows. NULL is not a violation: the
    predicate carries its own ``IS NOT NULL`` guard.

    Args:
        quoted_column: An already-quoted column reference.
        dialect: Dialect supplying the length expression and placeholder.
        min_val: Inclusive lower bound, or None.
        max_val: Inclusive upper bound, or None.

    Returns:
        The expressions and their binds.

    Example:
        expressions, binds = _fragment_string_length('"code"', dialect, 1, 10)
    """
    condition, condition_binds = string_length_condition(quoted_column, dialect, min_val, max_val)
    return (
        (_COUNT_STAR_SQL, f"SUM(CASE WHEN {condition} THEN 1 ELSE 0 END)"),
        condition_binds,
    )


def _fragment_whitespace(
    quoted_column: str, dialect: Dialect, mode: Any
) -> tuple[tuple[str, ...], tuple[Any, ...]]:
    """Return the aggregates counting values failing a whitespace mode.

    Args:
        quoted_column: An already-quoted column reference.
        dialect: Dialect supplying the placeholder.
        mode: One of the closed WHITESPACE modes.

    Returns:
        The expressions and their binds.

    Example:
        expressions, binds = _fragment_whitespace('"code"', dialect, "blank_only")
    """
    condition, condition_binds = whitespace_condition(quoted_column, dialect, mode)
    return (
        (_COUNT_STAR_SQL, f"SUM(CASE WHEN {condition} THEN 1 ELSE 0 END)"),
        condition_binds,
    )


def _run_aggregate(
    cursor: Any,
    dialect: Dialect,
    from_clause: str,
    expressions: Sequence[str],
    binds: Sequence[Any],
) -> tuple[Any, ...]:
    """Run one aggregate query and return its single row.

    Args:
        cursor: Open DBAPI cursor.
        dialect: Dialect assembling the statement.
        from_clause: An already-quoted table reference, joins included.
        expressions: The aggregates to project. Must not be empty.
        binds: Values for the placeholders, in order.

    Returns:
        The row, one value per expression.

    Example:
        values = _run_aggregate(cursor, dialect, '"t"', ["COUNT(*)"], ())
    """
    cursor.execute(dialect.select_aggregates_sql(from_clause, list(expressions)), tuple(binds))
    row = cursor.fetchone()
    return tuple(row)


def _issue(
    run_id: str,
    rule: RuleConfig,
    table: DiscoveredTable,
    column_name: str | None,
    *,
    message: str,
    evidence: dict[str, Any],
    severity: IssueSeverity | None = None,
) -> DQIssue:
    """Build a DQIssue for *rule* against one column.

    Every issue this module raises names the same (run, rule, table, column),
    so assembling them in one place keeps that from drifting between the six
    call sites that used to repeat it.

    Args:
        run_id: Pipeline run identifier.
        rule: The rule that produced the finding.
        table: The table it ran against.
        column_name: The column it ran against.
        message: Human-readable finding.
        evidence: Counts backing the finding. Never the offending rows.
        severity: Overrides the rule's severity, for findings about the rule
            itself rather than about the data.

    Returns:
        The issue.

    Example:
        issue = _issue(run_id, rule, table, "email", message="...", evidence={})
    """
    # ``rule.dimension`` is a validated ``str``: the RuleConfig field
    # validator (NEW-Q) guarantees closed-set membership at construction,
    # so the cast records an invariant the model layer already enforces —
    # the ``DQDimension`` annotation on ``DQIssue.dimension`` is a
    # compile-time guard only, and the storage CHECK is the runtime backstop.
    return DQIssue(
        issue_id=str(uuid.uuid4()),
        run_id=run_id,
        dimension=cast(DQDimension, rule.dimension),
        severity=severity or rule.severity,
        message=message,
        evidence=evidence,
        schema_name=table.schema_name,
        table_name=table.table_name,
        column_name=column_name,
        rule_name=rule.name,
    )


def _json_safe_evidence_value(value: Any) -> Any:
    """Coerce a driver value into something ``json.dumps`` accepts.

    A PostgreSQL ``SUM(numeric)`` arrives as ``Decimal``, a ``MIN`` over a
    date column as a ``date``, a binary column as ``bytes`` — and
    ``json.dumps`` refuses all three (``NEW-AF`` was exactly this crash on
    the metric path, and issue evidence reaches the same serialiser). The
    policy mirrors ``dqt.sql.profiling._json_safe_metadata_value``: values
    json already owns pass through, ``Decimal`` becomes its exact decimal
    string (not a lossy float), temporal values their ISO form, binary a
    bounded hex preview, anything else ``str()``.

    Args:
        value: Whatever the driver returned inside an aggregate result.

    Returns:
        A value ``json.dumps`` serialises without needing ``default``.

    Example:
        assert _json_safe_evidence_value(Decimal("12.50")) == "12.50"
    """
    if value is None or isinstance(value, bool | str):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, bytes | bytearray):
        preview = bytes(value[:16])
        return preview.hex() + ("..." if len(value) > 16 else "")
    return str(value)


def _within_tolerance(
    difference: Any,
    reference: Any,
    tolerance: float | None,
    tolerance_percent: float | None,
) -> bool:
    """Whether a reconciliation difference is inside the configured tolerance.

    The semantics, fixed by tests and documented in GETTING-STARTED:

    - a difference of zero passes under any configuration;
    - an absolute ``tolerance`` passes when ``difference <= tolerance``;
    - ``tolerance_percent`` is relative to the **reference** value:
      ``difference <= percent / 100 * |reference|``. A zero reference gives
      the percent rung nothing to be relative to, so only the absolute rung
      (or exact equality) can pass it;
    - with neither parameter the comparison is exact;
    - with both, passing either is passing.

    Args:
        difference: ``abs(primary - reference)``, precomputed by the caller.
        reference: The reference side's value (the percent is relative to it).
        tolerance: The absolute tolerance, or ``None``.
        tolerance_percent: The percent tolerance, or ``None``.

    Returns:
        Whether the pair is within tolerance.

    Example:
        assert _within_tolerance(5.0, 100.0, 5.0, None) is True
    """
    if difference == 0:
        return True
    if tolerance is not None and difference <= tolerance:
        return True
    return (
        tolerance_percent is not None
        and reference != 0
        and difference <= (tolerance_percent / 100.0) * abs(reference)
    )


def _reconciliation_tolerance(rule: RuleConfig, key: str) -> float | None:
    """Read one tolerance parameter and refuse anything that is not ≥ 0.

    Absent means "compare exactly"; present-but-wrong is a configuration
    mistake reported before any query runs. ``bool`` is refused on purpose:
    it is an ``int`` in Python, and ``tolerance: true`` is a YAML typo that
    would otherwise mean "tolerance 1" and pass silently. An explicit
    ``null`` is refused the same way — it is a half-written value, not a
    deliberate absence.

    Args:
        rule: The rule being compiled.
        key: ``"tolerance"`` or ``"tolerance_percent"``.

    Returns:
        The tolerance as a float, or ``None`` when the key is absent.

    Raises:
        RuleEvaluationError: If present and not a non-negative number.

    Example:
        tolerance = _reconciliation_tolerance(rule, "tolerance")
    """
    if key not in rule.params:
        return None
    value = rule.params[key]
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        raise RuleEvaluationError(
            f"{rule.expression} params.{key} must be a number greater than or equal to 0 "
            f"(or absent), got {value!r}."
        )
    return float(value)


#: The most distinct groups a grouped reconciliation may materialise on the
#: client (parity DQT-09). Each side is fetched with a ``LIMIT`` of cap+1, so
#: a side returning cap+1 rows means more than *cap* distinct groups exist —
#: refused loudly rather than materialised, keeping memory flat (AGENTS.md
#: "Performance rules").
_CROSS_CONNECTION_GROUP_CAP = 10_000


def _to_decimal(value: Any) -> Decimal | None:
    """Coerce one side of a reconciliation into an exact ``Decimal``.

    The cross-connection comparison must not drift on financial sums, so the
    two sides are compared as ``Decimal``. An integer is exact; a ``Decimal``
    (what a PostgreSQL ``SUM(numeric)`` arrives as) passes through; a float
    goes through ``str`` so the decimal the driver reported is kept rather
    than its binary artifact. ``None`` stays ``None`` (an all-NULL side);
    ``bool`` is refused — it is an ``int`` in Python and would silently mean
    zero or one.

    Args:
        value: One side's aggregate, as the driver returned it.

    Returns:
        The value as ``Decimal``, or ``None``.

    Raises:
        RuleEvaluationError: If *value* is a ``bool``.

    Example:
        assert _to_decimal(0.1) == Decimal("0.1")
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise RuleEvaluationError(
            f"A reconciliation value must be a number, not a bool (got {value!r})."
        )
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    return Decimal(str(value))


def _within_tolerance_decimal(
    difference: Decimal,
    reference: Decimal,
    tolerance: float | None,
    tolerance_percent: float | None,
) -> bool:
    """:func:`_within_tolerance`'s semantics, computed entirely in ``Decimal``.

    The percent rung divides and multiplies in ``Decimal`` (never float), so a
    financial comparison cannot drift. The semantics mirror
    :func:`_within_tolerance` exactly: zero passes; an absolute tolerance
    passes ``difference <= tolerance``; a percent tolerance is of the
    reference (a zero reference gives it nothing to be relative to); with
    neither, the comparison is exact.

    Args:
        difference: ``abs(primary - reference)``, as ``Decimal``.
        reference: The reference side's value, as ``Decimal``.
        tolerance: The absolute tolerance, or ``None``.
        tolerance_percent: The percent tolerance, or ``None``.

    Returns:
        Whether the pair is within tolerance.

    Example:
        assert _within_tolerance_decimal(Decimal("1"), Decimal("199"), 1.5, None)
    """
    if difference == 0:
        return True
    if tolerance is not None and difference <= Decimal(str(tolerance)):
        return True
    return (
        tolerance_percent is not None
        and reference != 0
        and difference <= (Decimal(str(tolerance_percent)) / 100) * abs(reference)
    )


#: The SQL aggregate that counts every row — the measure behind the count-
#: based expressions and the row-count rules (S1192: one definition, not six).
_COUNT_STAR_SQL = "COUNT(*)"

#: The completeness check's expression name, spelled once (S1192).
_NOT_NULL_EXPRESSION = "NOT NULL"

#: The expressions whose verdict is a count of violations — the only ones a
#: thresholds ladder applies to. The rest have their own knob (FRESHNESS:
#: max_age; ROW_COUNT: min/max; the reconciliation pair: tolerance) or
#: produce no count at all (SCHEMA_MATCH compares shapes).
#: DATE_GAP counts missing business days; its percent denominator is the
#: business days in the span — the one table-level count expression that
#: HAS a denominator, which is why it is not in _TABLE_LEVEL_COUNT_EXPRESSIONS.
COUNT_BASED_EXPRESSIONS = frozenset(
    {
        _NOT_NULL_EXPRESSION,
        "UNIQUE",
        "RANGE",
        "REGEX",
        "REFERENCE",
        "STRING_LENGTH",
        "WHITESPACE",
        "MONOTONIC",
        "COLUMN_ORDER",
        "TEMPORAL_WINDOW",
        "PARENT_COVERAGE",
        "UNIQUE_TOGETHER",
        "FOREIGN_KEY",
        "CONDITIONAL_NOT_NULL",
        "DATE_GAP",
        "KEY_DIFF",
    }
)

#: The table-level members of the set above. Their aggregates do not compute
#: the table's row count, so percent thresholds have no denominator here.
_TABLE_LEVEL_COUNT_EXPRESSIONS = frozenset(
    {"UNIQUE_TOGETHER", "FOREIGN_KEY", "CONDITIONAL_NOT_NULL", "KEY_DIFF"}
)

#: The expressions a row filter may narrow: the column-level
#: count-based ones, whose aggregates are ordinary aggregates over
#: unqualified columns — they run inside a filtered derived table unchanged.
#: The table-level expressions carry derived-table/CASE shapes that need
#: per-fragment filter integration, and REFERENCE compares through qualified
#: references a derived table does not carry; both are refused by name.
_FILTERABLE_EXPRESSIONS = frozenset(
    {
        _NOT_NULL_EXPRESSION,
        "UNIQUE",
        "RANGE",
        "REGEX",
        "STRING_LENGTH",
        "WHITESPACE",
        "COLUMN_ORDER",
    }
)

#: How many rows a failing check's sample carries. An arbitrary bounded
#: page — no ordering is claimed, because the dialect's LIMIT/TOP returns
#: "any rows" — capped because the evidence is storage and a reviewer's
#: reading time.
SAMPLE_ROW_LIMIT = 5

#: The expressions whose violating rows the engine can name — the ones
#: ``params.sample_rows`` can sample. v1 (parity 1.6b) covered the three
#: whose violating rows are a single portable WHERE clause; 1.6c added the
#: three that need a row-extraction shape of their own: UNIQUE (duplicate
#: groups, via a window rank so the sampled rows are exactly the count's
#: "extra" rows), REFERENCE (the fragment's own violation condition —
#: built next to the aggregate, so sample and count cannot drift), and
#: REGEX (the dialect's own match predicate). Parity DQT-03 added
#: STRING_LENGTH and WHITESPACE, and DQT-05 COLUMN_ORDER (table-scoped,
#: but its predicate is the portable one), to the portable-predicate
#: group. The remaining table-level expressions still cannot: their
#: verdicts are about a table, not about rows.
_SAMPLEABLE_EXPRESSIONS = frozenset(
    {
        _NOT_NULL_EXPRESSION,
        "RANGE",
        "CONDITIONAL_NOT_NULL",
        "UNIQUE",
        "REFERENCE",
        "REGEX",
        "STRING_LENGTH",
        "WHITESPACE",
        "COLUMN_ORDER",
        "KEY_DIFF",
    }
)

#: How many of the worst failing groups a segmented check's evidence names
#: (parity DQT-08). The group *set* is never materialised: a summary statement
#: answers the totals in one row and a bounded fetch names the worst pages, so
#: the evidence is storage and a reviewer's reading time, not a function of how
#: many groups the table has.
MAX_GROUP_EVIDENCE = 10

#: The expressions a ``group_by`` may segment (parity DQT-08): the count-based
#: ones whose per-group violation is computable in SQL — a per-row predicate
#: summed per group (NOT NULL, RANGE, REGEX, CONDITIONAL_NOT_NULL, COLUMN_ORDER,
#: STRING_LENGTH, WHITESPACE), a per-group distinct-count difference (UNIQUE),
#: or a per-group count judged against bounds (ROW_COUNT). FRESHNESS is
#: deliberately absent: its verdict compares each group's newest timestamp
#: against *now* in Python (the engines disagree on date arithmetic), so an
#: exact grouped total would need every group's newest value on the client —
#: the unbounded group set this feature forbids — or engine-specific date
#: arithmetic in SQL, a dialect-layer change rather than a rule knob.
_GROUPABLE_EXPRESSIONS = frozenset(
    {
        _NOT_NULL_EXPRESSION,
        "UNIQUE",
        "RANGE",
        "REGEX",
        "CONDITIONAL_NOT_NULL",
        "COLUMN_ORDER",
        "ROW_COUNT",
        "STRING_LENGTH",
        "WHITESPACE",
    }
)

#: The groupable expressions whose per-group violations are a sum of a shared
#: per-row predicate. UNIQUE (a distinct-count difference) and ROW_COUNT (a
#: count judged against bounds) are groupable but not of this shape, so they
#: are handled apart in :func:`_segmented_violations`.
_GROUPABLE_PREDICATE_EXPRESSIONS = frozenset(
    {
        _NOT_NULL_EXPRESSION,
        "RANGE",
        "REGEX",
        "CONDITIONAL_NOT_NULL",
        "COLUMN_ORDER",
        "STRING_LENGTH",
        "WHITESPACE",
    }
)


def _maybe_sample(
    rule: RuleConfig,
    dialect: Dialect,
    from_clause: str,
    condition: str,
    binds: tuple[Any, ...],
    columns: Sequence[str] | None = None,
) -> tuple[str | None, tuple[Any, ...]]:
    """The sample statement for a rule that asked for one, or nothing.

    The bounded read goes through the dialect's own ``limited_select_sql``,
    so LIMIT/TOP is the dialect's business, not ours. The condition mirrors
    the aggregate's violating-row predicate exactly — the samples and the
    count are the same rows, or the feature is a lie.

    Args:
        rule: The rule being compiled.
        dialect: Dialect supplying the bounded-read syntax.
        from_clause: The table reference (or derived table) the check reads.
        condition: The violating-row predicate body, without WHERE.
        binds: Values for the condition's placeholders.
        columns: What to project, already quoted — or None for ``*``. The
            extraction shapes need explicit columns: a window rank or a join
            column rides the FROM clause, and ``*`` would carry them into
            the evidence as if they were data.

    Returns:
        ``(statement, binds)`` when ``params.sample_rows`` is true,
        ``(None, ())`` otherwise.

    Example:
        statement, binds = _maybe_sample(rule, dialect, '"t"', '"c" IS NULL', ())
    """
    if not rule.params.get("sample_rows"):
        return None, ()
    statement = dialect.limited_select_sql(
        from_clause,
        list(columns) if columns is not None else ["*"],
        where_clause=condition,
        limit=SAMPLE_ROW_LIMIT,
    )
    return statement, binds


def _attach_sample_rows(
    cursor: Any,
    statement: str,
    binds: tuple[Any, ...],
    issues: list[DQIssue],
) -> list[DQIssue]:
    """Run a failing check's bounded sample read and attach the rows.

    The rows ride the issue's evidence, so they flow into the run store,
    the JSON export and the HTML report without any of them knowing what
    a sample is. A failure here is not swallowed: it propagates like any
    other query failure, and the group retry reports it — a diagnostic
    extra must not become a silent second verdict.

    Args:
        cursor: Open DBAPI cursor, after the group query was consumed.
        statement: The bounded sample read.
        binds: Its bind values.
        issues: The failing check's issues, one per target by design.

    Returns:
        The issues, each carrying ``sample_rows`` in its evidence.

    Example:
        attached = _attach_sample_rows(cursor, sql, (), issues)
    """
    cursor.execute(statement, binds)
    columns = [str(description[0]) for description in cursor.description]
    rows = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
    return [replace(issue, evidence={**issue.evidence, "sample_rows": rows}) for issue in issues]


#: The SQL each filter operator produces. The closed set is the point: a
#: rule file is trusted input, and "trusted" still does not mean "arbitrary
#: SQL" — the same reasoning the expression set rests on.
_FILTER_OPERATORS: dict[str, str] = {
    "equals": "{column} = {placeholder}",
    "not_equals": "{column} <> {placeholder}",
    "is_null": "{column} IS NULL",
    "is_not_null": "{column} IS NOT NULL",
    "greater_than": "{column} > {placeholder}",
    "greater_or_equal": "{column} >= {placeholder}",
    "less_than": "{column} < {placeholder}",
    "less_or_equal": "{column} <= {placeholder}",
}


def _filter_predicate(
    rule_filter: RuleFilter,
    table: DiscoveredTable,
    dialect: Dialect,
) -> tuple[str, tuple[Any, ...]]:
    """The predicate body (and its binds) narrowing a rule to its rows.

    The column is checked against the discovered table before any SQL is
    built: a typo'd column is a configuration mistake named as one, not a
    driver error discovered mid-query. The value is bound, never
    interpolated; the column's own affinity governs the comparison, the same
    rules that govern every other bound in the engine.

    Args:
        rule_filter: The validated filter from the rule config.
        table: The target table.
        dialect: Dialect supplying quoting and the placeholder.

    Returns:
        The predicate body (without ``WHERE``) and the value to bind, if the
        operator takes one.

    Raises:
        RuleEvaluationError: If the column is not one of the table's.

    Example:
        body, binds = _filter_predicate(
            RuleFilter(column="status", op="equals", value="active"),
            table,
            dialect,
        )
    """
    known = {c.column_name for c in table.columns}
    if rule_filter.column not in known:
        raise RuleEvaluationError(
            f"The filter column {rule_filter.column!r} is not a column of "
            f"{table.table_name!r}. Known columns: {sorted(known)}."
        )
    template = _FILTER_OPERATORS[rule_filter.op]
    body = template.format(
        column=dialect.quote_identifier(rule_filter.column),
        placeholder=dialect.parameter_placeholder,
    )
    needs_value = rule_filter.op not in ("is_null", "is_not_null")
    return body, (rule_filter.value,) if needs_value else ()


def _threshold_tier(count: int, total_rows: int, thresholds: RuleThresholds) -> str | None:
    """Which tier a violation count reaches, or None.

    ``"critical"`` when the critical bound is reached, else ``"fail"`` when
    the fail bound is, else ``"warn"`` when only the warn bound is,
    ``None`` when no bound is reached — and always ``None`` at zero
    violations, whatever the bounds say: a ladder cannot invent a finding
    out of clean data. Bounds are inclusive. The critical tier (parity
    DQT-03) is checked first: the model's monotonicity guarantees a count
    reaching it has reached every lower rung. Percent bounds resolve
    against *total_rows*, the population the check actually evaluates — the
    total row count, or the non-NULL checked count for REFERENCE; a zero
    population makes the count zero, which the zero rule already handles.

    Args:
        count: The rule's violation count.
        total_rows: The population the percent bounds are of.
        thresholds: The validated ladder.

    Returns:
        ``"critical"``, ``"fail"``, ``"warn"``, or ``None``.

    Example:
        assert _threshold_tier(5, 10, RuleThresholds(fail_at=3)) == "fail"
    """
    if count == 0:
        return None

    def effective(count_bound: float | None, percent_bound: float | None) -> float | None:
        if count_bound is not None:
            return float(count_bound)
        if percent_bound is not None and total_rows > 0:
            return percent_bound * total_rows / 100.0
        return None

    critical_bound = effective(thresholds.critical_at, thresholds.critical_percent_at)
    fail_bound = effective(thresholds.fail_at, thresholds.fail_percent_at)
    warn_bound = effective(thresholds.warn_at, thresholds.warn_percent_at)
    if critical_bound is not None and count >= critical_bound:
        return "critical"
    if fail_bound is not None and count >= fail_bound:
        return "fail"
    if warn_bound is not None and count >= warn_bound:
        return "warn"
    return None


def _describe_bound(count_bound: float | None, percent_bound: float | None) -> str:
    """Render one tier's bound for the issue message.

    Args:
        count_bound: The tier's count bound, or None.
        percent_bound: The tier's percent bound, or None.

    Returns:
        The bound as written (``"10"``, ``"0.5%"``), or ``"-"`` when the
        tier has no bound.

    Example:
        assert _describe_bound(10, None) == "10"
        assert _describe_bound(None, 0.5) == "0.5%"
    """
    if count_bound is not None:
        return f"{count_bound:g}"
    if percent_bound is not None:
        return f"{percent_bound:g}%"
    return "-"


def _apply_thresholds(
    issues: list[DQIssue],
    *,
    count: int,
    total_rows: int,
    thresholds: RuleThresholds | None,
    base_severity: IssueSeverity,
) -> list[DQIssue]:
    """Apply a rule's threshold ladder to its issues.

    No thresholds (the default) returns the issues untouched — every rule
    written before the ladder exists behaves exactly as before. With
    thresholds, zero violations produce nothing, reaching the fail bound
    keeps the rule's severity, reaching only the warn bound reports at
    ``"warning"`` — the warn tier's severity is warning by definition,
    whatever the rule says — and reaching the critical bound (parity
    DQT-03) reports at ``"critical"``: the third rung is an escalation the
    rule file decides, not a description of the rule. Each surviving issue
    gains a threshold annotation in its message and a ``threshold_tier``
    key in its evidence, so a reader of the report can tell which rung of
    the ladder fired. The annotation names the critical bound only when the
    ladder has one, so two-tier messages stay byte-identical to before.

    Args:
        issues: The issues the decode produced (empty when the count is
            zero).
        count: The rule's violation count.
        total_rows: The population the percent bounds are of.
        thresholds: The validated ladder, or None.
        base_severity: The rule's severity — the fail tier's severity.

    Returns:
        The final issues: possibly empty (below both bounds), possibly
        re-tiered.

    Example:
        kept = _apply_thresholds(
            [issue],
            count=3,
            total_rows=10,
            thresholds=RuleThresholds(fail_at=10),
            base_severity="error",
        )
    """
    if not issues or thresholds is None:
        return issues
    tier = _threshold_tier(count, total_rows, thresholds)
    if tier is None:
        return []
    severity: IssueSeverity
    if tier == "warn":
        severity = "warning"
    elif tier == "critical":
        severity = "critical"
    else:
        severity = base_severity
    critical_suffix = ""
    if thresholds.critical_at is not None or thresholds.critical_percent_at is not None:
        critical_suffix = (
            f", critical {_describe_bound(thresholds.critical_at, thresholds.critical_percent_at)}"
        )
    suffix = (
        f" Thresholds: {tier} tier (count {count}; "
        f"warn {_describe_bound(thresholds.warn_at, thresholds.warn_percent_at)}, "
        f"fail {_describe_bound(thresholds.fail_at, thresholds.fail_percent_at)}"
        f"{critical_suffix})."
    )
    return [
        replace(
            issue,
            severity=severity,
            message=issue.message + suffix,
            evidence={**issue.evidence, "threshold_tier": tier},
        )
        for issue in issues
    ]


def _compile_unique_together(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    dialect: Dialect,
    qualified_table: str,
) -> _CompiledCheck:
    """Compile a UNIQUE_TOGETHER check: is the column combination unique?

    Split out of :func:`_compile_table_check` so the dispatcher stays a
    dispatcher and each table-level expression's compile lives in one place
    (S3776). The aggregate, the decode, and the "no denominator" total_rows
    are unchanged.

    Args:
        run_id: The current run.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        dialect: Resolved dialect.
        qualified_table: The pre-qualified target table.

    Returns:
        The compiled check.

    Raises:
        RuleEvaluationError: If params.columns is missing or not a column set.

    Example:
        check = _compile_unique_together("run-1", rule, 0, table, dialect, qt)
    """
    columns = _require_columns(rule, "columns", table)
    from_clause, expressions, binds = _fragment_unique_together(qualified_table, columns, dialect)
    combination = ", ".join(columns)

    def decode_unique_together(values: Sequence[Any]) -> list[DQIssue]:
        duplicated = int(values[0])
        if duplicated == 0:
            return []
        issue = _issue(
            run_id,
            rule,
            table,
            None,
            message=(
                f"({combination}) is not unique in '{table.table_name}': "
                f"{duplicated} combination(s) appear more than once."
            ),
            evidence={"columns": list(columns), "duplicated_combinations": duplicated},
        )
        return _apply_thresholds(
            [issue],
            # total_rows 0: this aggregate has no row count, and percent
            # thresholds were refused at compile time — the 0 is the
            # honest "no denominator", never used.
            count=duplicated,
            total_rows=0,
            thresholds=rule.thresholds,
            base_severity=rule.severity,
        )

    return _CompiledCheck(
        rule_index, table, None, from_clause, expressions, binds, decode_unique_together
    )


def _compile_foreign_key(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    dialect: Dialect,
    qualified_table: str,
) -> _CompiledCheck:
    """Compile a FOREIGN_KEY check: do child rows point at existing parents?

    Split out of :func:`_compile_table_check` so the dispatcher stays a
    dispatcher and each table-level expression's compile lives in one place
    (S3776). The reference validation, the fragment, and the decode are
    unchanged.

    Args:
        run_id: The current run.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        dialect: Resolved dialect.
        qualified_table: The pre-qualified target table.

    Returns:
        The compiled check.

    Raises:
        RuleEvaluationError: If the reference params are missing or malformed.

    Example:
        check = _compile_foreign_key("run-1", rule, 0, table, dialect, qt)
    """
    columns = _require_columns(rule, "columns", table)
    parent_name = rule.params.get("references_table")
    if not isinstance(parent_name, str) or not parent_name:
        raise RuleEvaluationError("FOREIGN_KEY requires params.references_table.")
    raw_parent_columns = rule.params.get("references_columns")
    if not isinstance(raw_parent_columns, list | tuple) or not raw_parent_columns:
        raise RuleEvaluationError(
            "FOREIGN_KEY requires params.references_columns as a non-empty list."
        )
    parent_columns = tuple(str(item) for item in raw_parent_columns)
    parent_table = dialect.qualified_identifier(
        rule.params.get("references_schema") or table.schema_name, parent_name
    )
    from_clause, expressions, binds = _fragment_foreign_key(
        qualified_table, columns, parent_table, parent_columns, dialect
    )
    child = ", ".join(columns)
    parent = f"{parent_name}({', '.join(parent_columns)})"

    def decode_foreign_key(values: Sequence[Any]) -> list[DQIssue]:
        orphans = int(values[0])
        if orphans == 0:
            return []
        issue = _issue(
            run_id,
            rule,
            table,
            None,
            message=(
                f"{orphans} row(s) in '{table.table_name}' reference a "
                f"'{parent_name}' row that does not exist ({child} -> {parent})."
            ),
            evidence={
                "orphan_rows": orphans,
                "columns": list(columns),
                "references": parent,
            },
        )
        return _apply_thresholds(
            [issue],
            count=orphans,
            total_rows=0,  # no row count in this aggregate; percents refused
            thresholds=rule.thresholds,
            base_severity=rule.severity,
        )

    return _CompiledCheck(
        rule_index, table, None, from_clause, expressions, binds, decode_foreign_key
    )


def _checked_optional_columns(
    rule: RuleConfig, key: str, table: DiscoveredTable
) -> tuple[str, ...]:
    """Read an optional column-list param and check it against the table.

    Unlike :func:`_require_columns`, an absent key is allowed (it yields the
    empty tuple); a present-but-empty or unknown-column value is refused by
    name. Used for ``KEY_DIFF``'s optional ``compare_columns``.

    Args:
        rule: The rule being compiled.
        key: The params key to read.
        table: The table the columns are checked against.

    Returns:
        The column names, or the empty tuple when the key is absent.

    Raises:
        RuleEvaluationError: If present but not a non-empty list, or naming a
            column the table does not have.

    Example:
        columns = _checked_optional_columns(rule, "compare_columns", table)
    """
    raw = rule.params.get(key)
    if raw is None:
        return ()
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list | tuple) or not raw:
        raise RuleEvaluationError(
            f"{rule.expression} params.{key} must be a non-empty list of column names."
        )
    known = {column.column_name for column in table.columns}
    columns = tuple(str(item) for item in raw)
    unknown = [name for name in columns if name not in known]
    if unknown:
        raise RuleEvaluationError(
            f"{rule.expression} names {key} column(s) {unknown} that "
            f"'{table.table_name}' does not have. Known columns: {sorted(known)}."
        )
    return columns


def _key_diff_mismatch_predicate(compare_columns: tuple[str, ...], dialect: Dialect) -> str:
    """The NULL-safe inequality over the compare columns, portably.

    ``IS DISTINCT FROM`` would say this in one operator, but SQL Server
    before 2022 lacks it, so each column carries the three-way expansion the
    contract fixes: ``(a IS NULL AND b IS NOT NULL) OR (a IS NOT NULL AND
    b IS NULL) OR (a <> b)``. NULL-vs-NULL is agreement (the ``<>`` is
    UNKNOWN, not counted); NULL-vs-value and differing values are mismatches.

    Args:
        compare_columns: The columns to compare.
        dialect: Dialect supplying quoting.

    Returns:
        The predicate body (without ``WHERE``), an ``OR`` across columns.

    Example:
        pred = _key_diff_mismatch_predicate(("name",), dialect)
    """
    quote = dialect.quote_identifier
    return " OR ".join(
        f"((t.{quote(column)} IS NULL AND r.{quote(column)} IS NOT NULL) "
        f"OR (t.{quote(column)} IS NOT NULL AND r.{quote(column)} IS NULL) "
        f"OR (t.{quote(column)} <> r.{quote(column)}))"
        for column in compare_columns
    )


def _fragment_key_diff(
    qualified_target: str,
    qualified_reference: str,
    key_columns: tuple[str, ...],
    compare_columns: tuple[str, ...],
    dialect: Dialect,
) -> tuple[str, tuple[str, ...]]:
    """Return the one-row derived table counting KEY_DIFF's categories.

    Three disjoint categories plus the duplicate-key guard, each a one-row
    aggregate CROSS JOINed (the reconciliation / NEW-P shape, so empty tables
    still answer one row): ``missing_in_target`` (a reference anti-join),
    ``extra_in_target`` (a target anti-join), ``value_mismatch`` (an inner
    join whose rows differ on any compare column), and ``duplicate_key_groups``
    (key groups repeated on either side). Every key column joins at once and
    a row whose own key is NULL is excluded before the other side is examined
    — nothing joins to NULL, so leaving those in would count every unset key
    as a difference.

    Args:
        qualified_target: The already-quoted target table.
        qualified_reference: The already-quoted reference table.
        key_columns: The join keys, checked against the target by the caller.
        compare_columns: The value columns to compare (may be empty).
        dialect: Dialect used for quoting.

    Returns:
        The from clause and the four expressions reading its single row.

    Example:
        from_clause, expressions = _fragment_key_diff('"t"', '"r"', ("id",), ("name",), dialect)
    """
    quote = dialect.quote_identifier
    on_terms = " AND ".join(f"t.{quote(key)} = r.{quote(key)}" for key in key_columns)
    target_present = " AND ".join(f"t.{quote(key)} IS NOT NULL" for key in key_columns)
    reference_present = " AND ".join(f"r.{quote(key)} IS NOT NULL" for key in key_columns)
    target_probe = f"t.{quote(key_columns[0])}"
    reference_probe = f"r.{quote(key_columns[0])}"

    missing = (
        f"(SELECT COUNT(*) AS dqt_value FROM {qualified_reference} AS r "
        f"LEFT JOIN {qualified_target} AS t ON {on_terms} "
        f"WHERE {reference_present} AND {target_probe} IS NULL) AS dqt_missing"
    )
    extra = (
        f"(SELECT COUNT(*) AS dqt_value FROM {qualified_target} AS t "
        f"LEFT JOIN {qualified_reference} AS r ON {on_terms} "
        f"WHERE {target_present} AND {reference_probe} IS NULL) AS dqt_extra"
    )
    if compare_columns:
        mismatch = (
            f"(SELECT COUNT(*) AS dqt_value FROM {qualified_target} AS t "
            f"JOIN {qualified_reference} AS r ON {on_terms} "
            f"WHERE {_key_diff_mismatch_predicate(compare_columns, dialect)}) AS dqt_mismatch"
        )
    else:
        mismatch = "(SELECT 0 AS dqt_value) AS dqt_mismatch"
    keys = ", ".join(quote(key) for key in key_columns)
    dupes = (
        f"(SELECT COUNT(*) AS dqt_value FROM ("
        f"SELECT {keys} FROM {qualified_target} GROUP BY {keys} HAVING COUNT(*) > 1 "
        f"UNION ALL "
        f"SELECT {keys} FROM {qualified_reference} GROUP BY {keys} HAVING COUNT(*) > 1"
        f") AS dqt_dup) AS dqt_dupes"
    )
    from_clause = f"{missing} CROSS JOIN {extra} CROSS JOIN {mismatch} CROSS JOIN {dupes}"
    expressions = (
        "dqt_missing.dqt_value",
        "dqt_extra.dqt_value",
        "dqt_mismatch.dqt_value",
        "dqt_dupes.dqt_value",
    )
    return from_clause, expressions


def _key_diff_sample_statement(
    qualified_target: str,
    qualified_reference: str,
    key_columns: tuple[str, ...],
    compare_columns: tuple[str, ...],
    dialect: Dialect,
) -> str:
    """The bounded sample query: a few diff keys, each category-labelled.

    One statement — a ``UNION ALL`` of the three category sub-queries, each
    carrying a ``dqt_category`` tag, wrapped and bounded through the
    dialect's own limit syntax. Only run when ``sample_rows`` is asked.

    Args:
        qualified_target: The already-quoted target table.
        qualified_reference: The already-quoted reference table.
        key_columns: The join keys.
        compare_columns: The value columns (may be empty).
        dialect: Dialect supplying the bounded-read syntax.

    Returns:
        The sample statement.

    Example:
        sql = _key_diff_sample_statement('"t"', '"r"', ("id",), (), dialect)
    """
    quote = dialect.quote_identifier
    on_terms = " AND ".join(f"t.{quote(key)} = r.{quote(key)}" for key in key_columns)
    target_present = " AND ".join(f"t.{quote(key)} IS NOT NULL" for key in key_columns)
    reference_present = " AND ".join(f"r.{quote(key)} IS NOT NULL" for key in key_columns)
    reference_keys = ", ".join(f"r.{quote(key)}" for key in key_columns)
    target_keys = ", ".join(f"t.{quote(key)}" for key in key_columns)
    branches = [
        f"SELECT {reference_keys}, 'missing_in_target' AS dqt_category "
        f"FROM {qualified_reference} AS r LEFT JOIN {qualified_target} AS t ON {on_terms} "
        f"WHERE {reference_present} AND t.{quote(key_columns[0])} IS NULL",
        f"SELECT {target_keys}, 'extra_in_target' AS dqt_category "
        f"FROM {qualified_target} AS t LEFT JOIN {qualified_reference} AS r ON {on_terms} "
        f"WHERE {target_present} AND r.{quote(key_columns[0])} IS NULL",
    ]
    if compare_columns:
        branches.append(
            f"SELECT {target_keys}, 'value_mismatch' AS dqt_category "
            f"FROM {qualified_target} AS t JOIN {qualified_reference} AS r ON {on_terms} "
            f"WHERE {_key_diff_mismatch_predicate(compare_columns, dialect)}"
        )
    union = " UNION ALL ".join(branches)
    return dialect.limited_select_sql(f"({union}) AS dqt_sample", ["*"], limit=SAMPLE_ROW_LIMIT)


def _compile_key_diff(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    dialect: Dialect,
    qualified_table: str,
) -> _CompiledCheck:
    """Compile a KEY_DIFF check: compare two tables key by key.

    Split out of :func:`_compile_table_check` so the dispatcher stays a
    dispatcher (S3776). One aggregate query counts the three categories and
    the duplicate-key guard; a ``sample_rows`` rule adds one bounded sample
    query. Duplicate keys short-circuit to a loud finding — the join would
    multiply rows, so the counts are suppressed rather than reported wrong.

    Args:
        run_id: The current run.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        dialect: Resolved dialect.
        qualified_table: The pre-qualified target table.

    Returns:
        The compiled check.

    Raises:
        RuleEvaluationError: If key_columns or reference_table are missing, a
            column is unknown, or the params are malformed.

    Example:
        check = _compile_key_diff("run-1", rule, 0, table, dialect, qt)
    """
    key_columns = _require_columns(rule, "key_columns", table)
    reference_name = rule.params.get("reference_table")
    if not isinstance(reference_name, str) or not reference_name:
        raise RuleEvaluationError("KEY_DIFF requires params.reference_table.")
    compare_columns = _checked_optional_columns(rule, "compare_columns", table)
    qualified_reference = dialect.qualified_identifier(
        rule.params.get("reference_schema") or table.schema_name, reference_name
    )
    from_clause, expressions = _fragment_key_diff(
        qualified_table, qualified_reference, key_columns, compare_columns, dialect
    )
    sample_statement = (
        _key_diff_sample_statement(
            qualified_table, qualified_reference, key_columns, compare_columns, dialect
        )
        if rule.params.get("sample_rows")
        else None
    )
    target = table.table_name
    key_label = ", ".join(key_columns)

    def decode_key_diff(values: Sequence[Any]) -> list[DQIssue]:
        missing = int(values[0] or 0)
        extra = int(values[1] or 0)
        mismatch = int(values[2] or 0)
        dupes = int(values[3] or 0)
        if dupes > 0:
            return [
                _issue(
                    run_id,
                    rule,
                    table,
                    None,
                    message=(
                        f"KEY_DIFF: {dupes} duplicate key group(s) on "
                        f"'{target}' or '{reference_name}' by {key_label} — the "
                        "comparison is unreliable; fix the duplicates first."
                    ),
                    evidence={
                        "duplicate_key_groups": dupes,
                        "key_columns": list(key_columns),
                        "primary_table": target,
                        "reference_table": reference_name,
                    },
                )
            ]
        total = missing + extra + mismatch
        if total == 0:
            return []
        evidence: dict[str, Any] = {
            "missing_in_target_count": missing,
            "extra_in_target_count": extra,
            "value_mismatch_count": mismatch,
            "total_discrepancy": total,
            "key_columns": list(key_columns),
            "primary_table": target,
            "reference_table": reference_name,
        }
        if compare_columns:
            evidence["compare_columns"] = list(compare_columns)
        issue = _issue(
            run_id,
            rule,
            table,
            None,
            message=(
                f"KEY_DIFF: {total} key(s) differ between '{target}' and "
                f"'{reference_name}' ({missing} missing in target, {extra} extra "
                f"in target, {mismatch} value mismatch)."
            ),
            evidence=evidence,
        )
        return _apply_thresholds(
            [issue],
            count=total,
            total_rows=0,  # no row-count denominator here; percents refused
            thresholds=rule.thresholds,
            base_severity=rule.severity,
        )

    return _CompiledCheck(
        rule_index,
        table,
        None,
        from_clause,
        expressions,
        (),
        decode_key_diff,
        sample_statement=sample_statement,
    )


def _compile_conditional_not_null(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    dialect: Dialect,
    qualified_table: str,
) -> _CompiledCheck:
    """Compile a CONDITIONAL_NOT_NULL check: then_column when when_column = X.

    Split out of :func:`_compile_table_check` so the dispatcher stays a
    dispatcher and each table-level expression's compile lives in one place
    (S3776). The fragment, the sample, and the decode are unchanged.

    Args:
        run_id: The current run.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        dialect: Resolved dialect.
        qualified_table: The pre-qualified target table.

    Returns:
        The compiled check, with its sample statement.

    Raises:
        RuleEvaluationError: If the when/then columns or when_equals are missing.

    Example:
        check = _compile_conditional_not_null("run-1", rule, 0, table, dialect, qt)
    """
    when_column = _require_columns(rule, "when_column", table)
    then_column = _require_columns(rule, "then_column", table)
    if "when_equals" not in rule.params:
        raise RuleEvaluationError("CONDITIONAL_NOT_NULL requires params.when_equals.")
    expected = rule.params["when_equals"]
    expressions, binds = _fragment_conditional_not_null(
        when_column[0], then_column[0], expected, dialect
    )
    sample_statement, sample_binds = _maybe_sample(
        rule,
        dialect,
        qualified_table,
        f"{dialect.quote_identifier(when_column[0])} = {dialect.parameter_placeholder} "
        f"AND {dialect.quote_identifier(then_column[0])} IS NULL",
        (expected,),
    )

    def decode_conditional(values: Sequence[Any]) -> list[DQIssue]:
        breaches = int(values[0] or 0)
        if breaches == 0:
            return []
        issue = _issue(
            run_id,
            rule,
            table,
            None,
            message=(
                f"{breaches} row(s) in '{table.table_name}' have "
                f"{when_column[0]} = {expected!r} but no {then_column[0]}."
            ),
            evidence={
                "breach_count": breaches,
                "when_column": when_column[0],
                "then_column": then_column[0],
            },
        )
        return _apply_thresholds(
            [issue],
            count=breaches,
            total_rows=0,  # no row count in this aggregate; percents refused
            thresholds=rule.thresholds,
            base_severity=rule.severity,
        )

    return _CompiledCheck(
        rule_index,
        table,
        None,
        qualified_table,
        expressions,
        binds,
        decode_conditional,
        sample_statement=sample_statement,
        sample_binds=sample_binds,
    )


def _compile_column_order_check(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    dialect: Dialect,
    effective_table: str,
    filter_binds: tuple[Any, ...],
) -> _CompiledCheck:
    """Compile a COLUMN_ORDER check: one row's two columns, compared.

    Table-scoped (one target per table; the columns are named in params),
    but intercepted in :func:`_compile_check` before the table-level
    dispatch, because it is filterable and the derived table plus the
    filter's binds have to ride with it. The predicate is the shared one
    from :mod:`dqt.sql._column_order`, so the count, the sample and the
    quarantine move name the same rows by construction; NULLs on either
    side are not violations.

    Args:
        run_id: Pipeline run identifier.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        dialect: Resolved dialect.
        effective_table: The FROM (possibly the filtered derived table).
        filter_binds: The filter's binds, ahead of the condition's (there
            are none: the operator is a map value, the columns are
            identifiers checked against the table).

    Returns:
        The compiled check, with its sample.

    Raises:
        RuleEvaluationError: If a column is missing or unknown, the two
            sides are the same column, or the operator is outside the
            closed map.

    Example:
        check = _compile_column_order_check(
            "run-1", rule, 0, table, dialect, et, ()
        )
    """
    left_columns = _require_columns(rule, "left_column", table)
    right_columns = _require_columns(rule, "right_column", table)
    if len(left_columns) != 1 or len(right_columns) != 1:
        raise RuleEvaluationError(
            "COLUMN_ORDER takes exactly one column in params.left_column and "
            f"params.right_column (got {len(left_columns)} and {len(right_columns)})."
        )
    left, right = left_columns[0], right_columns[0]
    if left == right:
        raise RuleEvaluationError(
            "COLUMN_ORDER params.left_column and params.right_column must differ "
            f"(both are '{left}')."
        )
    raw_op = rule.params.get("op")
    sql_op = checked_operator(raw_op)

    quoted_left = dialect.quote_identifier(left)
    quoted_right = dialect.quote_identifier(right)
    condition = column_order_condition(quoted_left, quoted_right, sql_op)
    expressions = (_COUNT_STAR_SQL, f"SUM(CASE WHEN {condition} THEN 1 ELSE 0 END)")
    sample_statement, sample_binds = _maybe_sample(
        rule, dialect, effective_table, condition, filter_binds
    )

    def decode_column_order(values: Sequence[Any]) -> list[DQIssue]:
        total, breaches = int(values[0]), int(values[1] or 0)
        if breaches == 0:
            return []
        issue = _issue(
            run_id,
            rule,
            table,
            None,
            message=(
                f"{breaches} row(s) in '{table.table_name}' violate "
                f"{left} {raw_op} {right} (rows with NULL on either side are "
                "not violations)."
            ),
            evidence={
                "breach_count": breaches,
                "left_column": left,
                "right_column": right,
                "op": raw_op,
                "total_rows": total,
            },
        )
        return _apply_thresholds(
            [issue],
            count=breaches,
            total_rows=total,
            thresholds=rule.thresholds,
            base_severity=rule.severity,
        )

    return _CompiledCheck(
        rule_index,
        table,
        None,
        effective_table,
        expressions,
        (),
        decode_column_order,
        sample_statement=sample_statement,
        sample_binds=sample_binds,
        filter_binds=filter_binds,
    )


def _compile_table_check(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    dialect: Dialect,
    expression: str,
    discovered: Sequence[DiscoveredTable],
) -> _CompiledCheck:
    """Compile a check that is about a table rather than a column.

    Args:
        run_id: The current run.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        dialect: Resolved dialect.
        expression: The already-normalised expression keyword.
        discovered: The run's discovered tables, so ``SCHEMA_MATCH`` can
            resolve its reference without a query.

    Returns:
        The compiled check, with ``column_name`` set to None.

    Raises:
        RuleEvaluationError: If the rule's parameters do not describe a
            runnable check.

    Example:
        check = _compile_table_check(
            run_id, rule, 0, table, dialect, "UNIQUE_TOGETHER", discovered
        )
    """
    qualified_table = dialect.qualified_identifier(table.schema_name, table.table_name)

    # The table-level aggregates do not compute the table's row count, so a
    # percent threshold has no denominator here. Count thresholds need no
    # denominator and are fine.
    if (
        rule.thresholds is not None
        and expression in _TABLE_LEVEL_COUNT_EXPRESSIONS
        and (
            rule.thresholds.warn_percent_at is not None
            or rule.thresholds.fail_percent_at is not None
        )
    ):
        raise RuleEvaluationError(
            f"{expression} does not compute the table's row count, so a percent "
            "threshold has no denominator here. Use count bounds (warn_at/fail_at), "
            "or a column-level expression (NOT NULL, UNIQUE, RANGE, REGEX, "
            "REFERENCE), whose aggregates include the row count."
        )

    if expression == "UNIQUE_TOGETHER":
        return _compile_unique_together(run_id, rule, rule_index, table, dialect, qualified_table)

    if expression == "FOREIGN_KEY":
        return _compile_foreign_key(run_id, rule, rule_index, table, dialect, qualified_table)

    if expression == "KEY_DIFF":
        return _compile_key_diff(run_id, rule, rule_index, table, dialect, qualified_table)

    # ROW_COUNT_MATCH / AGGREGATE_MATCH are dispatched in _compile_check
    # (before the table-level dispatch), because the pair-fetch path needs the
    # run's connection and the named reference connections in hand.

    if expression == "FRESHNESS":
        return _compile_freshness(run_id, rule, rule_index, table, dialect)

    if expression == "ROW_COUNT":
        return _compile_row_count(run_id, rule, rule_index, table, dialect)

    if expression == "SCHEMA_MATCH":
        return _compile_schema_match(run_id, rule, rule_index, table, dialect, discovered)

    if expression == "SCHEMA_SPEC":
        return _compile_schema_spec(run_id, rule, rule_index, table, dialect)

    if expression == "DATE_GAP":
        return _compile_date_gap(run_id, rule, rule_index, table, dialect)

    if expression == "TEMPORAL_WINDOW":
        return _compile_temporal_window(run_id, rule, rule_index, table, dialect, discovered)

    if expression == "PARENT_COVERAGE":
        return _compile_parent_coverage(run_id, rule, rule_index, table, dialect, discovered)

    return _compile_conditional_not_null(run_id, rule, rule_index, table, dialect, qualified_table)


#: The aggregate functions ``AGGREGATE_MATCH`` reconciles, a closed set for
#: the same reason the expressions are one: a rule file is trusted input,
#: and "trusted" still does not mean "arbitrary SQL".
_RECONCILIATION_AGGREGATES = ("SUM", "AVG", "MIN", "MAX", "COUNT")


def _reconciliation_measure(
    rule: RuleConfig, table: DiscoveredTable, dialect: Dialect, expression: str
) -> tuple[str | None, str, str, str]:
    """Determine the measure a reconciliation compares, and its label.

    Split out of :func:`_compile_reconciliation` so the measure discipline —
    ROW_COUNT_MATCH measures ``COUNT(*)``; AGGREGATE_MATCH validates its
    column, its aggregate against the closed set, and the dialect's support
    for that aggregate over the column's type — lives in one place (S3776).

    Args:
        rule: The rule to compile.
        table: The target table.
        dialect: Resolved dialect.
        expression: ``ROW_COUNT_MATCH`` or ``AGGREGATE_MATCH``.

    Returns:
        The reconciled column (None for ROW_COUNT_MATCH), the aggregate, the
        SQL measure, and the human label.

    Raises:
        RuleEvaluationError: If the params do not describe a runnable measure.

    Example:
        column, aggregate, measure, label = _reconciliation_measure(
            rule, table, dialect, "AGGREGATE_MATCH"
        )
    """
    if expression == "ROW_COUNT_MATCH":
        return None, "", _COUNT_STAR_SQL, _COUNT_STAR_SQL
    columns = _require_columns(rule, "column", table)
    if len(columns) != 1:
        raise RuleEvaluationError(
            f"AGGREGATE_MATCH takes exactly one column in params.column, got {len(columns)}."
        )
    column = columns[0]
    raw_aggregate = rule.params.get("aggregate")
    aggregate = raw_aggregate.strip().upper() if isinstance(raw_aggregate, str) else ""
    if aggregate not in _RECONCILIATION_AGGREGATES:
        allowed = ", ".join(_RECONCILIATION_AGGREGATES)
        raise RuleEvaluationError(
            f"AGGREGATE_MATCH requires params.aggregate from the closed set ({allowed}), "
            f"got {raw_aggregate!r}."
        )
    data_type = next((c.data_type for c in table.columns if c.column_name == column), "")
    if aggregate in ("SUM", "AVG") and not dialect.supports_mean(data_type):
        raise RuleEvaluationError(
            f"{aggregate} over '{column}' is not meaningful on {data_type} in this "
            "dialect; the closed set is SUM, AVG, MIN, MAX, COUNT — pick the one "
            "this type supports."
        )
    if aggregate in ("MIN", "MAX") and not dialect.supports_min_max(data_type):
        raise RuleEvaluationError(
            f"{aggregate} over '{column}' is not meaningful on {data_type} in this "
            "dialect; the closed set is SUM, AVG, MIN, MAX, COUNT — pick the one "
            "this type supports."
        )
    return (
        column,
        aggregate,
        f"{aggregate}({dialect.quote_identifier(column)})",
        f"{aggregate}({column})",
    )


def _reconciliation_decode(
    values: Sequence[Any],
    run_id: str,
    rule: RuleConfig,
    table: DiscoveredTable,
    column: str | None,
    aggregate: str,
    expression: str,
    measure_label: str,
    reference_name: str,
    tolerance: float | None,
    tolerance_percent: float | None,
) -> list[DQIssue]:
    """Turn one reconciliation row into issues: the two sides' values, compared.

    Split out of :func:`_compile_reconciliation` so the decode lives in one
    place and the compiler reads as the compile it is (S3776). The NULL
    agreements, the one-sided NULL, the tolerance comparison, and the evidence
    fields are the settled NEW-P semantics, unchanged.

    Args:
        values: The primary and reference aggregate values, in order.
        run_id: The current run.
        rule: The rule being compiled.
        table: The target table.
        column: The reconciled column, or None for ROW_COUNT_MATCH.
        aggregate: The aggregate, or "" for ROW_COUNT_MATCH.
        expression: The expression keyword, for the message.
        measure_label: The human label of the measure.
        reference_name: The reference table's name, for the message.
        tolerance: The absolute tolerance, or None.
        tolerance_percent: The percent tolerance, or None.

    Returns:
        The issues: empty when the two sides agree within tolerance.

    Example:
        issues = _reconciliation_decode(values, "run-1", rule, table, None, "",
                                        "ROW_COUNT_MATCH", "COUNT(*)", "ref", 0.0, None)
    """
    primary, reference = values[0], values[1]
    evidence: dict[str, Any] = {
        "primary_table": table.table_name,
        "reference_table": reference_name,
        "primary_value": _json_safe_evidence_value(primary),
        "reference_value": _json_safe_evidence_value(reference),
        "tolerance": tolerance,
        "tolerance_percent": tolerance_percent,
    }
    if column is not None:
        evidence["column"] = column
        evidence["aggregate"] = aggregate
    if primary is None and reference is None:
        # Both sides agree there is no value: SUM over an all-NULL
        # column on both tables. Agreeing on nothing is agreement.
        return []
    if primary is None or reference is None:
        present = reference if primary is None else primary
        return [
            _issue(
                run_id,
                rule,
                table,
                column,
                message=(
                    f"{expression}: {measure_label} on '{table.table_name}' is NULL "
                    f"but on reference '{reference_name}' it is {present} — one side "
                    "has no value to compare."
                ),
                evidence=evidence | {"difference": None},
            )
        ]
    difference = abs(primary - reference)
    if _within_tolerance(difference, reference, tolerance, tolerance_percent):
        return []
    return [
        _issue(
            run_id,
            rule,
            table,
            column,
            message=(
                f"{expression}: {measure_label} on '{table.table_name}' is "
                f"{_json_safe_evidence_value(primary)} but "
                f"{_json_safe_evidence_value(reference)} on reference "
                f"'{reference_name}' (difference "
                f"{_json_safe_evidence_value(difference)})."
            ),
            evidence=evidence | {"difference": _json_safe_evidence_value(difference)},
        )
    ]


def _compile_reconciliation(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    dialect: Dialect,
    expression: str,
) -> _CompiledCheck:
    """Compile a cross-table reconciliation check.

    The design is borrowed from dbt-expectations' cross-table tests and
    Soda's reconciliation block: one aggregate of the target table against
    the same aggregate of a reference table, with an explicit tolerance.

    The statement's shape avoids the trap that ``UNIQUE_TOGETHER`` and
    ``FOREIGN_KEY`` used to fall into (NEW-P, fixed 2026-12-15): a scalar
    subquery in the SELECT list of ``SELECT ... FROM <table>`` returns
    **zero rows** when the table is empty — and an empty staging table is
    precisely when a reconciliation must speak. Each side here is therefore
    a one-row derived table (an aggregate query always returns exactly one
    row), and the two are CROSS JOINed, so the statement answers even when
    both tables are empty. The check pays for its own statement — the
    REFERENCE rule's join set the precedent — because sharing one would
    change which rows the other aggregates see.

    Args:
        run_id: The current run.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        dialect: Resolved dialect.
        expression: The already-normalised expression keyword.

    Returns:
        The compiled check. ``column_name`` is the reconciled column for
        ``AGGREGATE_MATCH`` and ``None`` for ``ROW_COUNT_MATCH``.

    Raises:
        RuleEvaluationError: If the parameters do not describe a runnable
            check: missing reference, unknown aggregate, a column the table
            does not have, an aggregate the dialect cannot compute over the
            column's type, or a tolerance that is not a number ≥ 0.

    Example:
        check = _compile_reconciliation(
            "run-1", rule, 0, table, dialect, "ROW_COUNT_MATCH"
        )
    """
    reference_name = rule.params.get("reference_table")
    if not isinstance(reference_name, str) or not reference_name:
        raise RuleEvaluationError(
            f"{expression} requires params.reference_table: the table to reconcile against."
        )
    reference_table = dialect.qualified_identifier(
        rule.params.get("reference_schema") or table.schema_name, reference_name
    )
    qualified_primary = dialect.qualified_identifier(table.schema_name, table.table_name)

    column, aggregate, measure, measure_label = _reconciliation_measure(
        rule, table, dialect, expression
    )

    tolerance = _reconciliation_tolerance(rule, "tolerance")
    tolerance_percent = _reconciliation_tolerance(rule, "tolerance_percent")

    from_clause = (
        f"(SELECT {measure} AS dqt_value FROM {qualified_primary}) AS dqt_primary "
        f"CROSS JOIN (SELECT {measure} AS dqt_value FROM {reference_table}) AS dqt_reference"
    )
    expressions = ("dqt_primary.dqt_value", "dqt_reference.dqt_value")

    def decode_reconciliation(values: Sequence[Any]) -> list[DQIssue]:
        return _reconciliation_decode(
            values,
            run_id,
            rule,
            table,
            column,
            aggregate,
            expression,
            measure_label,
            reference_name,
            tolerance,
            tolerance_percent,
        )

    return _CompiledCheck(
        rule_index, table, column, from_clause, expressions, (), decode_reconciliation
    )


def _pair_fetch_decode_guard(values: Sequence[Any]) -> list[DQIssue]:
    """The decode a pair-fetch check carries — and never runs.

    A pair-fetch check (grouped, cross-connection or filtered reconciliation,
    parity DQT-09) is run by :func:`_run_pair_fetch`, which
    :func:`apply_rules` calls directly; it never enters the shared-aggregate
    path that calls ``decode``. The guard exists so that if one ever did reach
    that path, it would raise rather than silently report nothing — the NEW-Q
    rule applied to the engine's own wiring.

    Args:
        values: Never read.

    Returns:
        Never returns.

    Raises:
        RuleEvaluationError: Always.

    Example:
        with pytest.raises(RuleEvaluationError):
            _pair_fetch_decode_guard(())
    """
    raise RuleEvaluationError(
        "internal: a pair-fetch check is run by _run_pair_fetch, not by the aggregate decode path."
    )


def _side_filter(
    filter_param: Any,
    table: DiscoveredTable,
    dialect: Dialect,
    expression: str,
    param_name: str,
    *,
    validate_column: bool,
) -> tuple[str | None, tuple[Any, ...]]:
    """One side's filter predicate for a reconciliation, or nothing.

    The filter is a ``RuleFilter``-shaped dict (``{column, op, value}``): the
    operator is the closed set, the value is bound, zero raw SQL (parity
    DQT-09). The source side's column is checked against the discovered
    table; the reference side may live on another connection this run never
    discovered, so its column is quoted but not validated against a schema —
    an unknown column there surfaces as a driver error, never as injection.

    Args:
        filter_param: The params value, or None when the side is unfiltered.
        table: The source table (the source side's column is checked against it).
        dialect: Dialect supplying quoting and the placeholder.
        expression: The expression keyword, for messages.
        param_name: ``source_filter`` or ``reference_filter``.
        validate_column: Whether to check the column against *table*.

    Returns:
        The predicate body and its binds, or ``(None, ())`` when unfiltered.

    Raises:
        RuleEvaluationError: If the filter is malformed or, on the source
            side, the column is unknown.

    Example:
        body, binds = _side_filter(
            {"column": "currency", "op": "equals", "value": "USD"},
            table, dialect, "AGGREGATE_MATCH", "source_filter", validate_column=True,
        )
    """
    if filter_param is None:
        return None, ()
    if not isinstance(filter_param, dict):
        raise RuleEvaluationError(
            f"{expression} params.{param_name} must be a filter object with column, op and value."
        )
    try:
        rule_filter = RuleFilter(**filter_param)
    except Exception as error:  # noqa: BLE001
        raise RuleEvaluationError(
            f"{expression} params.{param_name} is not a valid filter: {error}."
        ) from error
    if validate_column:
        return _filter_predicate(rule_filter, table, dialect)
    template = _FILTER_OPERATORS[rule_filter.op]
    body = template.format(
        column=dialect.quote_identifier(rule_filter.column),
        placeholder=dialect.parameter_placeholder,
    )
    needs_value = rule_filter.op not in ("is_null", "is_not_null")
    return body, (rule_filter.value,) if needs_value else ()


def _compile_pair_fetch(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    dialect: Dialect,
    expression: str,
    connection_config: ConnectionConfig | None,
    reference_connections: dict[str, ConnectionConfig],
) -> _CompiledCheck:
    """Compile a grouped, cross-connection or filtered reconciliation.

    Split out of :func:`_compile_reconciliation` (S3776) for parity DQT-09:
    the three things that stop a reconciliation being one CROSS JOIN — a
    ``group_by``, a ``reference_connection`` (the reference side lives on a
    second database), or a side filter. Each side becomes its own aggregate
    query — the source on the run's connection, the reference on its own when
    named — and the two are compared in Python on ``Decimal``. The group set
    is fetched with a bounded ``LIMIT`` so memory stays flat.

    Args:
        run_id: The current run.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The source (target) table.
        dialect: The source dialect.
        expression: The already-normalised expression keyword.
        connection_config: The run's connection (the source side).
        reference_connections: The named secondary connections.

    Returns:
        The compiled check, carrying its :class:`_PairFetchPlan`.

    Raises:
        RuleEvaluationError: If the reference table is missing, the reference
            connection is unknown or misnamed, a filter is malformed, a group
            column is unknown, or the measure/tolerance are invalid.

    Example:
        check = _compile_pair_fetch(
            "run-1", rule, 0, table, dialect, "AGGREGATE_MATCH", cfg, {"ref": ref_cfg}
        )
    """
    reference_name = rule.params.get("reference_table")
    if not isinstance(reference_name, str) or not reference_name:
        raise RuleEvaluationError(
            f"{expression} requires params.reference_table: the table to reconcile against."
        )

    reference_connection_name = rule.params.get("reference_connection")
    reference_config: ConnectionConfig | None = None
    reference_dialect = dialect
    if reference_connection_name is not None:
        if not isinstance(reference_connection_name, str) or not reference_connection_name:
            raise RuleEvaluationError(
                f"{expression} params.reference_connection must be a non-empty "
                "connection name, naming a DQPipelineConfig.reference_connections entry."
            )
        reference_config = reference_connections.get(reference_connection_name)
        if reference_config is None:
            known = sorted(reference_connections)
            raise RuleEvaluationError(
                f"{expression} params.reference_connection {reference_connection_name!r} "
                f"is not a configured reference connection. Known: {known}."
            )
        reference_dialect = get_dialect_for(reference_config)

    column, aggregate, measure, measure_label = _reconciliation_measure(
        rule, table, dialect, expression
    )
    tolerance = _reconciliation_tolerance(rule, "tolerance")
    tolerance_percent = _reconciliation_tolerance(rule, "tolerance_percent")
    group_columns = _checked_group_columns(rule, table)

    source_body, source_binds = _side_filter(
        rule.params.get("source_filter"),
        table,
        dialect,
        expression,
        "source_filter",
        validate_column=True,
    )
    reference_body, reference_binds = _side_filter(
        rule.params.get("reference_filter"),
        table,
        reference_dialect,
        expression,
        "reference_filter",
        validate_column=False,
    )

    qualified_primary = dialect.qualified_identifier(table.schema_name, table.table_name)
    source_from = qualified_primary
    if source_body is not None:
        source_from = (
            f"(SELECT * FROM {qualified_primary} WHERE {source_body}) AS "
            f"{dialect.quote_identifier('dqt_src_filtered')}"
        )
    reference_schema = rule.params.get("reference_schema") or table.schema_name
    qualified_reference = reference_dialect.qualified_identifier(reference_schema, reference_name)
    reference_from = qualified_reference
    if reference_body is not None:
        reference_from = (
            f"(SELECT * FROM {qualified_reference} WHERE {reference_body}) AS "
            f"{reference_dialect.quote_identifier('dqt_ref_filtered')}"
        )

    if expression == "ROW_COUNT_MATCH":
        reference_measure = _COUNT_STAR_SQL
    else:
        # AGGREGATE_MATCH always carries exactly one column (validated by
        # _reconciliation_measure); the cast records that invariant.
        reference_measure = f"{aggregate}({reference_dialect.quote_identifier(cast(str, column))})"

    grouped = bool(group_columns)
    if grouped:
        quoted_groups_src = tuple(dialect.quote_identifier(c) for c in group_columns)
        quoted_groups_ref = tuple(reference_dialect.quote_identifier(c) for c in group_columns)
        grouped_src = (
            f"SELECT {', '.join(quoted_groups_src)}, {measure} AS dqt_value "
            f"FROM {source_from} GROUP BY {', '.join(quoted_groups_src)}"
        )
        grouped_ref = (
            f"SELECT {', '.join(quoted_groups_ref)}, {reference_measure} AS dqt_value "
            f"FROM {reference_from} GROUP BY {', '.join(quoted_groups_ref)}"
        )
        limit = _CROSS_CONNECTION_GROUP_CAP + 1
        source_statement = dialect.limited_select_sql(
            f"({grouped_src}) AS {dialect.quote_identifier('dqt_grouped')}", ["*"], limit=limit
        )
        reference_statement = reference_dialect.limited_select_sql(
            f"({grouped_ref}) AS {reference_dialect.quote_identifier('dqt_grouped')}",
            ["*"],
            limit=limit,
        )
    else:
        source_statement = f"SELECT {measure} AS dqt_value FROM {source_from}"
        reference_statement = f"SELECT {reference_measure} AS dqt_value FROM {reference_from}"

    plan = _PairFetchPlan(
        source_statement=source_statement,
        source_binds=source_binds,
        reference_statement=reference_statement,
        reference_binds=reference_binds,
        reference_config=reference_config,
        group_columns=group_columns,
        grouped=grouped,
        column=column,
        aggregate=aggregate,
        expression=expression,
        measure_label=measure_label,
        reference_name=reference_name,
        tolerance=tolerance,
        tolerance_percent=tolerance_percent,
    )
    return _CompiledCheck(
        rule_index,
        table,
        column,
        qualified_primary,
        (),
        (),
        _pair_fetch_decode_guard,
        pair_fetch=plan,
    )


def _fetch_side(connection: Any, statement: str, binds: tuple[Any, ...]) -> list[tuple[Any, ...]]:
    """Run one side's aggregate and return its rows.

    Args:
        connection: The open DBAPI connection for this side.
        statement: The side's aggregate statement.
        binds: Its bind values.

    Returns:
        The rows, one per group (or one row for a scalar measure).

    Example:
        rows = _fetch_side(conn, "SELECT COUNT(*) AS dqt_value FROM t", ())
    """
    cursor = connection.cursor()
    try:
        cursor.execute(statement, binds)
        return list(cursor.fetchall())
    finally:
        cursor.close()


def _run_pair_fetch(
    run_id: str,
    rules: Sequence[RuleConfig],
    db_conn: Any,
    check: _CompiledCheck,
) -> list[DQIssue]:
    """Run one pair-fetch reconciliation: both sides, compared in Python.

    The source side runs on the run's connection; the reference side runs on
    its own when ``reference_connection`` named one (already enforced
    read-only at config load), else on the run's. A grouped comparison is
    capped at :data:`_CROSS_CONNECTION_GROUP_CAP` distinct groups — a side
    returning more is refused, never materialised. The comparison is on
    ``Decimal``, so a financial sum cannot drift.

    Args:
        run_id: The current run.
        rules: Every rule in the run, indexed by ``rule_index``.
        db_conn: The run's open connection (the source side).
        check: The pair-fetch check to run.

    Returns:
        The issues the reconciliation produced — empty when the sides agree.

    Raises:
        RuleEvaluationError: If a grouped side exceeds the group cap.

    Example:
        issues = _run_pair_fetch("run-1", rules, db_conn, check)
    """
    plan = cast(_PairFetchPlan, check.pair_fetch)
    rule = rules[check.rule_index]

    source_rows = _fetch_side(db_conn, plan.source_statement, plan.source_binds)
    if plan.reference_config is None:
        reference_rows = _fetch_side(db_conn, plan.reference_statement, plan.reference_binds)
    else:
        ref_conn = get_connection(plan.reference_config)
        try:
            reference_rows = _fetch_side(ref_conn, plan.reference_statement, plan.reference_binds)
        finally:
            ref_conn.close()

    if not plan.grouped:
        primary = source_rows[0][0] if source_rows else None
        reference = reference_rows[0][0] if reference_rows else None
        return _reconciliation_decode(
            [primary, reference],
            run_id,
            rule,
            check.table,
            plan.column,
            plan.aggregate,
            plan.expression,
            plan.measure_label,
            plan.reference_name,
            plan.tolerance,
            plan.tolerance_percent,
        )

    if (
        len(source_rows) > _CROSS_CONNECTION_GROUP_CAP
        or len(reference_rows) > _CROSS_CONNECTION_GROUP_CAP
    ):
        raise RuleEvaluationError(
            f"{plan.expression}: more than {_CROSS_CONNECTION_GROUP_CAP} distinct "
            "groups by "
            f"{', '.join(plan.group_columns)} — refusing to materialise the group "
            "set (AGENTS.md performance rules)."
        )

    width = len(plan.group_columns)
    source_map = {tuple(row[:width]): row[width] for row in source_rows}
    reference_map = {tuple(row[:width]): row[width] for row in reference_rows}
    all_keys = list(source_map.keys())
    all_keys.extend(key for key in reference_map if key not in source_map)

    mismatched: list[dict[str, Any]] = []
    for key in all_keys:
        primary_raw = source_map.get(key)
        reference_raw = reference_map.get(key)
        primary = _to_decimal(primary_raw)
        reference = _to_decimal(reference_raw)
        if primary is None and reference is None:
            continue
        if primary is None or reference is None:
            within = False
            difference_dec = Decimal(0)
        else:
            difference_dec = abs(primary - reference)
            within = _within_tolerance_decimal(
                difference_dec, reference, plan.tolerance, plan.tolerance_percent
            )
        if within:
            continue
        difference_display = (
            None
            if primary_raw is None or reference_raw is None
            else abs(primary_raw - reference_raw)
        )
        mismatched.append(
            {
                "group": {
                    col: _json_safe_evidence_value(value)
                    for col, value in zip(plan.group_columns, key, strict=True)
                },
                "primary_value": _json_safe_evidence_value(primary_raw),
                "reference_value": _json_safe_evidence_value(reference_raw),
                "difference": _json_safe_evidence_value(difference_display),
            }
        )

    if not mismatched:
        return []
    total_groups = len(all_keys)
    evidence: dict[str, Any] = {
        "primary_table": check.table.table_name,
        "reference_table": plan.reference_name,
        "group_by": list(plan.group_columns),
        "total_groups": total_groups,
        "mismatch_count": len(mismatched),
        "mismatched_groups": mismatched[:MAX_GROUP_EVIDENCE],
        "mismatched_groups_truncated": len(mismatched) > MAX_GROUP_EVIDENCE,
        "tolerance": plan.tolerance,
        "tolerance_percent": plan.tolerance_percent,
    }
    if plan.column is not None:
        evidence["column"] = plan.column
        evidence["aggregate"] = plan.aggregate
    issue = _issue(
        run_id,
        rule,
        check.table,
        plan.column,
        message=(
            f"{plan.expression}: {len(mismatched)} of {total_groups} group(s) by "
            f"{', '.join(plan.group_columns)} disagree beyond tolerance on "
            f"'{check.table.table_name}' vs '{plan.reference_name}'."
        ),
        evidence=evidence,
    )
    return [issue]


def _resolve_reference_table(
    rule: RuleConfig,
    key: str,
    expression: str,
    target: DiscoveredTable,
    discovered: Sequence[DiscoveredTable],
) -> DiscoveredTable:
    """Resolve ``params.<key>`` to a discovered table, by name.

    The name is matched against the run's discovered tables -- the same
    metadata the rest of the engine validates against -- preferring the
    target's own schema. An unknown name is a configuration mistake named
    as one, never a name that reaches SQL: an injection string fails here,
    before any statement is built.

    Args:
        rule: The rule to compile.
        key: The params key naming the table (``parent_table`` or
            ``child_table``).
        expression: The expression keyword, for error messages.
        target: The rule's target table; its schema is preferred.
        discovered: The run's discovered tables.

    Returns:
        The resolved table.

    Raises:
        RuleEvaluationError: If the key is missing, not a string, or names
            no discovered table.

    Example:
        parent = _resolve_reference_table(
            rule, "parent_table", "TEMPORAL_WINDOW", table, discovered
        )
    """
    raw = rule.params.get(key)
    if not isinstance(raw, str) or not raw:
        raise RuleEvaluationError(f"{expression} requires params.{key}: the table to join against.")
    candidates = [t for t in discovered if t.table_name == raw]
    if not candidates:
        known = sorted(t.table_name for t in discovered)
        raise RuleEvaluationError(
            f"{expression} params.{key} {raw!r} is not a table of this database. "
            f"Known tables: {known}."
        )
    preferred = [t for t in candidates if t.schema_name == target.schema_name]
    return preferred[0] if preferred else candidates[0]


def _checked_join_keys(
    rule: RuleConfig,
    expression: str,
    left_table: DiscoveredTable,
    right_table: DiscoveredTable,
    dialect: Dialect,
) -> tuple[str, list[tuple[str, str]]]:
    """Validate ``params.join_keys`` and build the ON terms.

    The pairs are ``[left_column, right_column]``: every column is checked
    against its own table's discovered columns, so an unknown name -- an
    injection string included -- is a configuration mistake named as one.
    Composite keys match whole: every pair rides the same ON clause, and
    a per-column comparison would call a partial match a match.

    Args:
        rule: The rule to compile.
        expression: The expression keyword, for error messages.
        left_table: The table whose columns are the pairs' left side (the
            child, for both expressions).
        right_table: The table whose columns are the pairs' right side
            (the parent, for both expressions).
        dialect: Dialect supplying quoting.

    Returns:
        The ON terms (aliased ``c.`` = left, ``p.`` = right) and the
        validated pairs.

    Raises:
        RuleEvaluationError: If the key is missing or empty, or a pair is
            malformed or names an unknown column.

    Example:
        on_terms, pairs = _checked_join_keys(rule, "PARENT_COVERAGE", child, parent, dialect)
    """
    raw = rule.params.get("join_keys")
    if not isinstance(raw, list | tuple) or not raw:
        raise RuleEvaluationError(
            f"{expression} requires params.join_keys: a non-empty list of "
            "[left_column, right_column] pairs."
        )
    left_columns = {column.column_name for column in left_table.columns}
    right_columns = {column.column_name for column in right_table.columns}
    pairs: list[tuple[str, str]] = []
    on_terms: list[str] = []
    for index, pair in enumerate(raw):
        if (
            not isinstance(pair, list | tuple)
            or len(pair) != 2
            or not all(isinstance(item, str) and item for item in pair)
        ):
            raise RuleEvaluationError(
                f"{expression} params.join_keys[{index}] must be a "
                f"[left_column, right_column] pair, got {pair!r}."
            )
        left, right = pair
        if left not in left_columns:
            raise RuleEvaluationError(
                f"{expression} join key column {left!r} is not a column of "
                f"'{left_table.table_name}'. Known columns: {sorted(left_columns)}."
            )
        if right not in right_columns:
            raise RuleEvaluationError(
                f"{expression} join key column {right!r} is not a column of "
                f"'{right_table.table_name}'. Known columns: {sorted(right_columns)}."
            )
        pairs.append((left, right))
        on_terms.append(f"c.{dialect.quote_identifier(left)} = p.{dialect.quote_identifier(right)}")
    return " AND ".join(on_terms), pairs


def _compile_temporal_window(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    dialect: Dialect,
    discovered: Sequence[DiscoveredTable],
) -> _CompiledCheck:
    """Compile a TEMPORAL_WINDOW check: a child event within a parent window.

    One ``INNER JOIN`` of the target (the child) against the discovered
    parent, one aggregate pass. Orphans are excluded by the join: a child
    row naming no parent is ``FOREIGN_KEY``'s question, and counting it
    here would make two rules answer one. A NULL upper bound is an OPEN
    interval -- the living person whose ``death_date IS NULL`` must not
    have every event violate the rule -- and a NULL event, or a NULL bound
    on a given row, makes that row's comparison UNKNOWN, which is not a
    violation. The bare aggregate answers even on an empty join (NEW-P).

    Args:
        run_id: Pipeline run identifier.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table (the child).
        dialect: Resolved dialect.
        discovered: The run's discovered tables, for the parent lookup.

    Returns:
        The compiled check; ``column_name`` is None (table-level target).

    Raises:
        RuleEvaluationError: If the params do not describe a runnable
            window: missing or unknown parent, missing event column, both
            bounds absent, an unknown bound column, or malformed join keys.

    Example:
        check = _compile_temporal_window("run-1", rule, 0, table, dialect, discovered)
    """
    parent = _resolve_reference_table(rule, "parent_table", "TEMPORAL_WINDOW", table, discovered)
    event_columns = _require_columns(rule, "event_column", table)
    if len(event_columns) != 1:
        raise RuleEvaluationError(
            "TEMPORAL_WINDOW takes exactly one column in params.event_column, "
            f"got {len(event_columns)}."
        )
    event_column = event_columns[0]
    start_column = rule.params.get("start_column")
    end_column = rule.params.get("end_column")
    if start_column is None and end_column is None:
        raise RuleEvaluationError(
            "TEMPORAL_WINDOW requires at least one of params.start_column or "
            "params.end_column: a window with no bound is not a window."
        )
    parent_columns = {column.column_name for column in parent.columns}
    for name, value in (("start_column", start_column), ("end_column", end_column)):
        if value is not None and (not isinstance(value, str) or value not in parent_columns):
            raise RuleEvaluationError(
                f"TEMPORAL_WINDOW params.{name} {value!r} is not a column of "
                f"'{parent.table_name}'. Known columns: {sorted(parent_columns)}."
            )
    on_terms, _ = _checked_join_keys(rule, "TEMPORAL_WINDOW", table, parent, dialect)

    child_ref = dialect.qualified_identifier(table.schema_name, table.table_name)
    parent_ref = dialect.qualified_identifier(parent.schema_name, parent.table_name)
    quoted_event = dialect.quote_identifier(event_column)
    failure_parts: list[str] = []
    if start_column is not None:
        failure_parts.append(f"NOT ({quoted_event} >= p.{dialect.quote_identifier(start_column)})")
    if end_column is not None:
        failure_parts.append(
            f"(p.{dialect.quote_identifier(end_column)} IS NOT NULL "
            f"AND NOT ({quoted_event} <= p.{dialect.quote_identifier(end_column)}))"
        )
    failure = " OR ".join(failure_parts)
    from_clause = f"{child_ref} AS c INNER JOIN {parent_ref} AS p ON {on_terms}"
    expressions = (
        _COUNT_STAR_SQL,
        f"SUM(CASE WHEN {failure} THEN 1 ELSE 0 END)",
    )

    def decode_temporal_window(values: Sequence[Any]) -> list[DQIssue]:
        total, violations = int(values[0]), int(values[1] or 0)
        if violations == 0:
            return []
        issue = _issue(
            run_id,
            rule,
            table,
            None,
            message=(
                f"{violations} joined row(s) of '{table.table_name}' are "
                f"outside the window for '{event_column}' against "
                f"'{parent.table_name}'."
            ),
            evidence={
                "out_of_window_count": violations,
                "total_rows": total,
                "parent_table": parent.table_name,
                "event_column": event_column,
                "start_column": start_column,
                "end_column": end_column,
            },
        )
        return _apply_thresholds(
            [issue],
            count=violations,
            total_rows=total,
            thresholds=rule.thresholds,
            base_severity=rule.severity,
        )

    return _CompiledCheck(
        rule_index, table, None, from_clause, expressions, (), decode_temporal_window
    )


def _compile_parent_coverage(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    dialect: Dialect,
    discovered: Sequence[DiscoveredTable],
) -> _CompiledCheck:
    """Compile a PARENT_COVERAGE check: every parent row has its children.

    One correlated aggregate per parent row -- ``COUNT(*)`` of the child
    matches, compared against the bound ``min_children`` -- inside a
    single ``SUM(CASE WHEN ...)`` over the target. No row is
    materialised; the bare outer aggregate answers even on an empty parent
    (NEW-P). A parent row whose join key is NULL matches nothing and is
    therefore uncovered: the contract says *every* row has at least
    ``min_children`` matching rows, and NULL matches no row -- the
    completeness rule flags the same row for its own defect.

    Args:
        run_id: Pipeline run identifier.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table (the parent).
        dialect: Resolved dialect.
        discovered: The run's discovered tables, for the child lookup.

    Returns:
        The compiled check; ``column_name`` is None (table-level target).

    Raises:
        RuleEvaluationError: If the params do not describe a runnable
            check: missing or unknown child, malformed join keys, or a
            ``min_children`` that is not an integer >= 0.

    Example:
        check = _compile_parent_coverage("run-1", rule, 0, table, dialect, discovered)
    """
    child = _resolve_reference_table(rule, "child_table", "PARENT_COVERAGE", table, discovered)
    min_children = rule.params.get("min_children", 1)
    if isinstance(min_children, bool) or not isinstance(min_children, int) or min_children < 0:
        raise RuleEvaluationError(
            "PARENT_COVERAGE params.min_children must be an integer >= 0 (or "
            f"absent), got {min_children!r}."
        )
    on_terms, pairs = _checked_join_keys(rule, "PARENT_COVERAGE", child, table, dialect)

    parent_ref = dialect.qualified_identifier(table.schema_name, table.table_name)
    child_ref = dialect.qualified_identifier(child.schema_name, child.table_name)
    condition = (
        f"(SELECT COUNT(*) FROM {child_ref} AS c WHERE {on_terms}) "
        f"< {dialect.parameter_placeholder}"
    )
    expressions = (
        _COUNT_STAR_SQL,
        f"SUM(CASE WHEN {condition} THEN 1 ELSE 0 END)",
    )

    def decode_parent_coverage(values: Sequence[Any]) -> list[DQIssue]:
        total, uncovered = int(values[0]), int(values[1] or 0)
        if uncovered == 0:
            return []
        issue = _issue(
            run_id,
            rule,
            table,
            None,
            message=(
                f"{uncovered} row(s) in '{table.table_name}' have fewer than "
                f"{min_children} matching rows in '{child.table_name}'."
            ),
            evidence={
                "undercovered_count": uncovered,
                "total_rows": total,
                "child_table": child.table_name,
                "join_keys": [list(pair) for pair in pairs],
                "min_children": min_children,
            },
        )
        return _apply_thresholds(
            [issue],
            count=uncovered,
            total_rows=total,
            thresholds=rule.thresholds,
            base_severity=rule.severity,
        )

    return _CompiledCheck(
        rule_index,
        table,
        None,
        f"{parent_ref} AS p",
        expressions,
        (min_children,),
        decode_parent_coverage,
    )


#: The units ``FRESHNESS`` accepts, and how many seconds each is worth. A
#: closed set for the same reason the aggregates are one: "week" or
#: "month" would make the threshold's meaning depend on a convention DQT
#: does not control.
_FRESHNESS_UNITS = {"minute": 60, "hour": 3600, "day": 86400}


def _freshness_age_seconds(value: Any) -> float | None:
    """How old a driver-returned timestamp value is, in seconds.

    The timezone rule, documented and tested: a naive value is read as
    UTC — DQT's reference frame, every clock in the package being
    ``datetime.now(UTC)`` — and an aware one is converted. SQLite holds
    dates as ISO-8601 text (this repo's own seed convention), so text is
    parsed; anything else returns ``None`` and the caller reports it rather
    than guessing. A negative age (a future value) passes the freshness
    check: this rule judges staleness, not clock sanity.

    Args:
        value: What MAX returned — a date, a datetime, ISO text, or None.

    Returns:
        The age in seconds, or ``None`` when the value carries no readable
        moment.

    Example:
        age = _freshness_age_seconds(datetime(2026, 1, 1, tzinfo=UTC))
        assert age is None or age >= 0
    """
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return (datetime.now(UTC) - moment.astimezone(UTC)).total_seconds()
    if isinstance(value, date):
        moment = datetime(value.year, value.month, value.day, tzinfo=UTC)
        return (datetime.now(UTC) - moment).total_seconds()
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return _freshness_age_seconds(parsed)
    return None


def _type_token(data_type: str) -> str:
    """The leading word of a reported type name, uppercased.

    ``VARCHAR(50)`` -> ``VARCHAR``, ``character varying(255)`` ->
    ``CHARACTER``, ``INTEGER`` -> ``INTEGER``. ``SCHEMA_MATCH`` compares
    shapes, not modifiers: lengths and precisions differ between
    environments without meaning a different column, and the dialects
    spell the same type differently.

    Args:
        data_type: The type name as discovery reported it.

    Returns:
        The first whitespace-or-parenthesis-delimited word.

    Example:
        assert _type_token("VARCHAR(50)") == "VARCHAR"
    """
    return re.split(r"[\s(]", data_type.strip().upper(), maxsplit=1)[0]


def _compile_freshness(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    dialect: Dialect,
) -> _CompiledCheck:
    """Compile a FRESHNESS check: is data still arriving?

    The aggregate (``MAX`` of the column) rides the table's shared query —
    a bare aggregate answers even on an empty table, which is the NEW-P
    lesson the reconciliation compiler took and this one keeps. The age is
    judged in Python because date arithmetic is where the dialects
    disagree; the timezone rule (naive means UTC) is documented in
    :func:`_freshness_age_seconds`.

    Args:
        run_id: The current run.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        dialect: Resolved dialect.

    Returns:
        The compiled check; its issues carry the column name.

    Raises:
        RuleEvaluationError: If the parameters do not describe a runnable
            check, or the dialect refuses MAX over the column's type.

    Example:
        check = _compile_freshness("run-1", rule, 0, table, dialect)
    """
    columns = _require_columns(rule, "column", table)
    if len(columns) != 1:
        raise RuleEvaluationError(
            f"FRESHNESS takes exactly one column in params.column, got {len(columns)}."
        )
    column = columns[0]

    max_age = rule.params.get("max_age")
    if isinstance(max_age, bool) or not isinstance(max_age, int | float) or max_age < 0:
        raise RuleEvaluationError(
            f"FRESHNESS requires params.max_age: a number >= 0 (got {max_age!r})."
        )
    raw_unit = rule.params.get("unit")
    unit = raw_unit.strip().lower() if isinstance(raw_unit, str) else ""
    if unit not in _FRESHNESS_UNITS:
        allowed = ", ".join(sorted(_FRESHNESS_UNITS))
        raise RuleEvaluationError(
            f"FRESHNESS requires params.unit from the closed set ({allowed}), got {raw_unit!r}."
        )

    data_type = next((c.data_type for c in table.columns if c.column_name == column), "")
    if not dialect.supports_min_max(data_type):
        raise RuleEvaluationError(
            f"FRESHNESS over '{column}' is not meaningful on {data_type} in this "
            "dialect: it refuses MAX over this type."
        )

    qualified_table = dialect.qualified_identifier(table.schema_name, table.table_name)
    quoted_column = dialect.quote_identifier(column)
    threshold_seconds = float(max_age) * _FRESHNESS_UNITS[unit]

    def decode_freshness(values: Sequence[Any]) -> list[DQIssue]:
        value = values[0]
        if value is None:
            return [
                _issue(
                    run_id,
                    rule,
                    table,
                    column,
                    message=(
                        f"FRESHNESS: '{table.table_name}.{column}' has no timestamp "
                        "values (empty table or all NULL) -- data is not arriving."
                    ),
                    evidence={
                        "column": column,
                        "newest_value": None,
                        "age_seconds": None,
                        "max_age": max_age,
                        "unit": unit,
                    },
                )
            ]
        age = _freshness_age_seconds(value)
        if age is None:
            return [
                _issue(
                    run_id,
                    rule,
                    table,
                    column,
                    message=(
                        f"FRESHNESS: MAX('{column}') on '{table.table_name}' returned "
                        f"{type(value).__name__}, which is not a temporal value on this "
                        f"dialect; freshness cannot be judged. Value: {value!r}"
                    ),
                    evidence={
                        "column": column,
                        "newest_value": _json_safe_evidence_value(value),
                    },
                    severity="error",
                )
            ]
        if age <= threshold_seconds:
            return []
        return [
            _issue(
                run_id,
                rule,
                table,
                column,
                message=(
                    f"FRESHNESS: the newest '{table.table_name}.{column}' value is "
                    f"{age:.0f} seconds old, older than the {max_age} {unit} threshold "
                    f"({threshold_seconds:.0f} seconds)."
                ),
                evidence={
                    "column": column,
                    "newest_value": _json_safe_evidence_value(value),
                    "age_seconds": age,
                    "max_age": max_age,
                    "unit": unit,
                },
            )
        ]

    return _CompiledCheck(
        rule_index,
        table,
        column,
        qualified_table,
        (f"MAX({quoted_column})",),
        (),
        decode_freshness,
    )


def _validate_row_count_range(minimum: Any, maximum: Any) -> None:
    """Validate a ROW_COUNT rule's min/max bounds, or raise naming the problem.

    Split out of :func:`_compile_row_count` so the compile function stays a
    compile function and the bound discipline — an integer >= 0 or absent, at
    least one bound, an empty range refused — lives in one place (S3776).

    Args:
        minimum: The rule's ``params.min``, or None.
        maximum: The rule's ``params.max``, or None.

    Raises:
        RuleEvaluationError: If neither bound is given (a range rule that
            checks nothing is a false clean bill), a bound is not an integer
            >= 0, or the range is empty.

    Example:
        _validate_row_count_range(0, 100)
    """
    for name, value in (("min", minimum), ("max", maximum)):
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int) or value < 0
        ):
            raise RuleEvaluationError(
                f"ROW_COUNT params.{name} must be an integer >= 0 (or absent), got {value!r}."
            )
    if minimum is None and maximum is None:
        raise RuleEvaluationError(
            "ROW_COUNT requires params.min and/or params.max: a range rule with "
            "neither bound checks nothing, and checks nothing is a false clean bill."
        )
    if minimum is not None and maximum is not None and minimum > maximum:
        raise RuleEvaluationError(
            f"ROW_COUNT min ({minimum}) is above max ({maximum}); the range is empty."
        )


def _compile_row_count(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    dialect: Dialect,
) -> _CompiledCheck:
    """Compile a ROW_COUNT check: did the load land a plausible count?

    An absolute range (``min``/``max``), not a comparison against another
    table -- that is ``ROW_COUNT_MATCH``'s job. ``COUNT(*)`` is an ordinary
    aggregate: it rides the shared query and answers on an empty table.

    Args:
        run_id: The current run.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        dialect: Resolved dialect.

    Returns:
        The compiled check.

    Raises:
        RuleEvaluationError: If neither bound is given (a range rule that
            checks nothing is a false clean bill), a bound is not an
            integer >= 0, or the range is empty.

    Example:
        check = _compile_row_count("run-1", rule, 0, table, dialect)
    """
    minimum = rule.params.get("min")
    maximum = rule.params.get("max")
    _validate_row_count_range(minimum, maximum)

    qualified_table = dialect.qualified_identifier(table.schema_name, table.table_name)

    def decode_row_count(values: Sequence[Any]) -> list[DQIssue]:
        count = int(values[0])
        breaches: list[str] = []
        if minimum is not None and count < minimum:
            breaches.append(f"{count} row(s) is below the minimum {minimum}")
        if maximum is not None and count > maximum:
            breaches.append(f"{count} row(s) is above the maximum {maximum}")
        if not breaches:
            return []
        return [
            _issue(
                run_id,
                rule,
                table,
                None,
                message=f"ROW_COUNT: {' and '.join(breaches)} on '{table.table_name}'.",
                evidence={"row_count": count, "min": minimum, "max": maximum},
            )
        ]

    return _CompiledCheck(
        rule_index, table, None, qualified_table, (_COUNT_STAR_SQL,), (), decode_row_count
    )


def _compile_schema_match(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    dialect: Dialect,
    discovered: Sequence[DiscoveredTable],
) -> _CompiledCheck:
    """Compile a SCHEMA_MATCH check: do two tables still have the same shape?

    A pure comparison of the already-discovered column metadata -- no query
    runs at all, which is why it can answer "the migration dropped a
    column" without touching the data, and why a typo'd reference table is
    caught at compile time instead of as a driver error.

    v1 compares the leading type token (``VARCHAR(50)`` matches
    ``VARCHAR(100)``): lengths and precisions differ between environments
    without meaning a different column. The three difference classes --
    columns missing from the target, extra columns in the target, type
    mismatches -- are one issue. The evidence lists are schema metadata,
    not row sets, so they are complete rather than bounded.

    Args:
        run_id: The current run.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        dialect: Resolved dialect.
        discovered: The run's discovered tables.

    Returns:
        The compiled check. Its decode returns the verdict computed at
        compile time; the check contributes no expressions, so no query
        runs for it.

    Raises:
        RuleEvaluationError: If the reference table is missing from the
            parameters or was not discovered.

    Example:
        check = _compile_schema_match("run-1", rule, 0, table, dialect, discovered)
    """
    reference_name = rule.params.get("reference_table")
    if not isinstance(reference_name, str) or not reference_name:
        raise RuleEvaluationError(
            "SCHEMA_MATCH requires params.reference_table: the table to compare shapes with."
        )
    reference_schema = rule.params.get("reference_schema") or table.schema_name
    reference = next(
        (
            candidate
            for candidate in discovered
            if candidate.table_name == reference_name and candidate.schema_name == reference_schema
        ),
        None,
    )
    if reference is None:
        known = sorted(candidate.table_name for candidate in discovered)
        raise RuleEvaluationError(
            f"SCHEMA_MATCH reference table {reference_name!r} (schema "
            f"{reference_schema!r}) was not discovered. Known tables: {known}."
        )

    target_columns = {c.column_name: c.data_type for c in table.columns}
    reference_columns = {c.column_name: c.data_type for c in reference.columns}
    missing = sorted(set(reference_columns) - set(target_columns))
    extra = sorted(set(target_columns) - set(reference_columns))
    mismatches = sorted(
        (name, target_columns[name], reference_columns[name])
        for name in set(target_columns) & set(reference_columns)
        if _type_token(target_columns[name]) != _type_token(reference_columns[name])
    )

    qualified_table = dialect.qualified_identifier(table.schema_name, table.table_name)

    if not (missing or extra or mismatches):

        def decode_agrees(_: Sequence[Any]) -> list[DQIssue]:
            return []

        return _CompiledCheck(rule_index, table, None, qualified_table, (), (), decode_agrees)

    def _named(names: list[str]) -> str:
        if not names:
            return ""
        shown = ", ".join(names[:5])
        return f" ({shown}{'...' if len(names) > 5 else ''})"

    issue = _issue(
        run_id,
        rule,
        table,
        None,
        message=(
            f"SCHEMA_MATCH: '{table.table_name}' differs from "
            f"'{reference.table_name}': {len(missing)} column(s) missing"
            f"{_named(missing)}, {len(extra)} extra{_named(extra)}, "
            f"{len(mismatches)} type mismatch(es)."
        ),
        evidence={
            "reference_table": reference.table_name,
            "missing_columns": missing,
            "missing_count": len(missing),
            "extra_columns": extra,
            "extra_count": len(extra),
            "type_mismatches": [
                {"column": name, "target_type": target, "reference_type": ref}
                for name, target, ref in mismatches
            ],
            "type_mismatch_count": len(mismatches),
        },
    )

    def decode_differs(_: Sequence[Any]) -> list[DQIssue]:
        return [issue]

    return _CompiledCheck(rule_index, table, None, qualified_table, (), (), decode_differs)


def _compile_schema_spec(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    dialect: Dialect,
) -> _CompiledCheck:
    """Compile a SCHEMA_SPEC check: does the table match its declared spec?

    A pure comparison of the already-discovered column metadata against
    ``params.expected_columns`` — no query runs at all, the shape
    :func:`_compile_schema_match` established. The spec is
    ``{column: {"type"?: str, "nullable"?: bool}}`` plus
    ``allow_extra_columns`` (default False): a column the table has but
    the spec does not name is an extra, and extras are violations unless
    the rule says to allow them.

    The type comparison follows SCHEMA_MATCH's settled semantics: the
    leading type token (``VARCHAR(50)`` matches ``VARCHAR(100)``), because
    lengths and precisions differ between environments without meaning a
    different column. Unknown keys inside a spec entry are refused by
    name — a typo'd ``typeul`` is a configuration mistake, never a key
    that silently does nothing (NEW-Q).

    Args:
        run_id: The current run.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        dialect: Resolved dialect.

    Returns:
        The compiled check. Its decode returns the verdict computed at
        compile time; the check contributes no expressions, so no query
        runs for it.

    Raises:
        RuleEvaluationError: If the params do not describe a runnable
            spec.

    Example:
        check = _compile_schema_spec("run-1", rule, 0, table, dialect)
    """
    expected = rule.params.get("expected_columns")
    if not isinstance(expected, dict) or not expected:
        raise RuleEvaluationError(
            "SCHEMA_SPEC requires params.expected_columns: a non-empty object of "
            '{column: {"type"?, "nullable"?}} — the shape the table must have.'
        )
    allow_extra = rule.params.get("allow_extra_columns", False)
    if not isinstance(allow_extra, bool):
        raise RuleEvaluationError(
            "SCHEMA_SPEC params.allow_extra_columns must be a boolean (or absent), "
            f"got {allow_extra!r}."
        )
    for column, spec in expected.items():
        if not isinstance(column, str) or not column:
            raise RuleEvaluationError(
                f"SCHEMA_SPEC expected_columns keys must be non-empty column names, got {column!r}."
            )
        if not isinstance(spec, dict):
            raise RuleEvaluationError(
                f"SCHEMA_SPEC expected_columns[{column!r}] must be an object with "
                f"optional 'type' (string) and 'nullable' (boolean) keys, got {spec!r}."
            )
        unknown = set(spec) - {"type", "nullable"}
        if unknown:
            raise RuleEvaluationError(
                f"SCHEMA_SPEC expected_columns[{column!r}] has unknown key(s) "
                f"{sorted(unknown)}; the spec accepts only 'type' and 'nullable' — "
                "a typo'd key is a configuration mistake named as one, never "
                "ignored."
            )
        if "type" in spec and (not isinstance(spec["type"], str) or not spec["type"]):
            raise RuleEvaluationError(
                f"SCHEMA_SPEC expected_columns[{column!r}].type must be a non-empty "
                f"string, got {spec['type']!r}."
            )
        if "nullable" in spec and not isinstance(spec["nullable"], bool):
            raise RuleEvaluationError(
                f"SCHEMA_SPEC expected_columns[{column!r}].nullable must be a "
                f"boolean, got {spec['nullable']!r}."
            )

    actual = {c.column_name: c for c in table.columns}
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected)) if not allow_extra else []
    type_mismatches = sorted(
        (name, spec["type"], actual[name].data_type)
        for name, spec in expected.items()
        if name in actual
        and "type" in spec
        and _type_token(spec["type"]) != _type_token(actual[name].data_type)
    )
    nullable_mismatches = sorted(
        (name, spec["nullable"], actual[name].nullable)
        for name, spec in expected.items()
        if name in actual
        and "nullable" in spec
        and bool(spec["nullable"]) != bool(actual[name].nullable)
    )

    qualified_table = dialect.qualified_identifier(table.schema_name, table.table_name)

    if not (missing or extra or type_mismatches or nullable_mismatches):

        def decode_agrees(_: Sequence[Any]) -> list[DQIssue]:
            return []

        return _CompiledCheck(rule_index, table, None, qualified_table, (), (), decode_agrees)

    issue = _issue(
        run_id,
        rule,
        table,
        None,
        message=(
            f"SCHEMA_SPEC: '{table.table_name}' does not match its spec: "
            f"{len(missing)} column(s) missing, {len(extra)} extra, "
            f"{len(type_mismatches)} type mismatch(es), "
            f"{len(nullable_mismatches)} nullable mismatch(es)."
        ),
        evidence={
            "missing_columns": missing,
            "missing_count": len(missing),
            "extra_columns": extra,
            "extra_count": len(extra),
            "type_mismatches": [
                {"column": name, "expected_type": expected_type, "actual_type": actual_type}
                for name, expected_type, actual_type in type_mismatches
            ],
            "type_mismatch_count": len(type_mismatches),
            "nullable_mismatches": [
                {
                    "column": name,
                    "expected_nullable": expected_nullable,
                    "actual_nullable": actual_nullable,
                }
                for name, expected_nullable, actual_nullable in nullable_mismatches
            ],
            "nullable_mismatch_count": len(nullable_mismatches),
            "allow_extra_columns": allow_extra,
        },
    )

    def decode_differs(_: Sequence[Any]) -> list[DQIssue]:
        return [issue]

    return _CompiledCheck(rule_index, table, None, qualified_table, (), (), decode_differs)


def _evaluation_error_issue(
    run_id: str,
    rule: RuleConfig,
    table: DiscoveredTable,
    column_name: str | None,
    error: Exception,
) -> DQIssue:
    """Report that a rule could not be evaluated.

    A rule DQT cannot run must say so rather than pass quietly: reporting a
    clean column that was never checked is a false clean bill of health.

    Args:
        run_id: Pipeline run identifier.
        rule: The rule that could not run.
        table: The table it targeted.
        column_name: The column it targeted.
        error: What went wrong.

    Returns:
        An error-severity issue naming the rule and the failure.

    Example:
        issue = _evaluation_error_issue(run_id, rule, table, "email", exc)
    """
    return _issue(
        run_id,
        rule,
        table,
        column_name,
        message=(
            f"Rule '{rule.name}' evaluation error on '{table.table_name}.{column_name}': {error}"
        ),
        evidence={"error": str(error)},
        severity="error",
    )


#: Expressions evaluated once per table rather than once per column. A rule
#: naming one of these is compiled with ``column_name=None``: the check is
#: about a combination of columns (or about a second table), so compiling it
#: per column would evaluate the same thing once for every column in the
#: table. ``ROW_COUNT_MATCH``/``AGGREGATE_MATCH`` carry their column in the
#: issue, not in the compile target.
#: How many distinct dates the bounded walk accepts before it refuses by
#: name. 36,600 is a hundred years of days: generous for any real
#: coverage table, and it keeps the Python walk's worst case (a set
#: operation per day) far below a second. A span beyond the cap is a
#: configuration surprise, not a workload to grind through — the same
#: reasoning as bounding a regex pattern's length.
_DATE_GAP_MAX_SPAN_DAYS = 36_600

#: How many named holidays ``params.exclude_dates`` may carry. A year of
#: daily holidays is 366 entries; the bound keeps the config a config.
_DATE_GAP_MAX_EXCLUDE_DATES = 366

#: How many missing days the evidence previews. The exact count lives in
#: ``missing_business_days``; the preview is the actionable part, bounded
#: by the standing rule that evidence never materialises the whole set.
_DATE_GAP_PREVIEW_LIMIT = 10

#: The strict machine format ``params.exclude_dates`` accepts: ISO-8601
#: extended form, ASCII digits. Python's ``\d`` would also match Persian
#: digits — the character class is deliberate, and the refusal names the
#: format (see :func:`_parse_iso_day`).
_ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _parse_iso_day(value: Any) -> date | None:
    """Parse a strict ISO-8601 ``YYYY-MM-DD`` day, ASCII digits only.

    ``exclude_dates`` is the machine format: Gregorian, extended form. The
    ASCII digit class is a deliberate refusal boundary, not an oversight:
    a Persian-digit date is named and rejected here rather than silently
    misread, and a Persian-*calendar* date needs a calendar-system
    decision this version does not make.

    Args:
        value: The raw parameter entry.

    Returns:
        The parsed day, or ``None`` when the entry is not the machine
        format.

    Example:
        assert _parse_iso_day("2026-05-12") == date(2026, 5, 12)
    """
    if not isinstance(value, str) or not _ISO_DAY.fullmatch(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _parse_date_gap_value(value: Any) -> date | None:
    """Parse one driver-returned value into the calendar day it names.

    The shapes follow from each engine's truth: PostgreSQL and SQL Server
    hand back real ``date`` objects for a ``date`` column; SQLite stores
    this repo's convention — ISO-8601 text — so text is parsed, and a
    timestamp-shaped literal's day is its calendar day *as stored*, never
    timezone-shifted (the documented divergence from the strict date-only
    gate on the other two engines). Anything else returns ``None`` and the
    caller reports it by name rather than guessing.

    Args:
        value: One fetched distinct value.

    Returns:
        The day the value names, or ``None`` when it names no day.

    Example:
        assert _parse_date_gap_value("2026-05-05") == date(2026, 5, 5)
        assert _parse_date_gap_value("not-a-date") is None
    """
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
        try:
            return datetime.fromisoformat(value).date()
        except ValueError:
            return None
    return None


def _date_gap_walk(
    first: date,
    last: date,
    exclude_weekends: bool,
    exclude_dates: set[date],
) -> tuple[list[date], int]:
    """Split the span into its business days and count the excluded ones.

    One iteration per day of the span — bounded by the walk cap, never by
    the table's row count. A day is excluded when it is a weekend under
    ``exclude_weekends`` or a named holiday; the two can overlap (a
    holiday landing on a Saturday) and a day is counted once.

    Args:
        first: The span's first day, inclusive.
        last: The span's last day, inclusive.
        exclude_weekends: Whether Saturday and Sunday are excluded.
        exclude_dates: The named holidays, as days.

    Returns:
        The business days in the span, in order, and the number of
        excluded days in it.

    Example:
        business, excluded = _date_gap_walk(date(2026, 5, 1), date(2026, 5, 3), True, set())
        assert business == [date(2026, 5, 1)]
        assert excluded == 2
    """
    business: list[date] = []
    excluded = 0
    day = first
    while day <= last:
        if (exclude_weekends and day.weekday() >= 5) or day in exclude_dates:
            excluded += 1
        else:
            business.append(day)
        day += timedelta(days=1)
    return business, excluded


def _parse_date_gap_exclusions(rule: RuleConfig) -> tuple[bool, set[date]]:
    """Read and validate DATE_GAP's exclusion params.

    Split out of :func:`_compile_date_gap` so the param discipline lives in
    one place and the compiler reads as the check it is (S3776).
    ``exclude_weekends`` must be a boolean; ``exclude_dates`` must be a
    bounded list of strict ISO-8601 days, ASCII digits — a Persian-digit
    date is refused by name, not misread.

    Args:
        rule: The rule to compile.

    Returns:
        The exclude-weekends flag and the parsed holiday set.

    Raises:
        RuleEvaluationError: If either param is malformed.

    Example:
        weekends, holidays = _parse_date_gap_exclusions(rule)
    """
    raw_weekends = rule.params.get("exclude_weekends", False)
    if not isinstance(raw_weekends, bool):
        raise RuleEvaluationError(
            f"DATE_GAP params.exclude_weekends must be a boolean (got {raw_weekends!r})."
        )

    exclude_dates: set[date] = set()
    raw_dates = rule.params.get("exclude_dates")
    if raw_dates is not None:
        if not isinstance(raw_dates, list | tuple) or len(raw_dates) > _DATE_GAP_MAX_EXCLUDE_DATES:
            raise RuleEvaluationError(
                f"DATE_GAP params.exclude_dates must be a list of at most "
                f"{_DATE_GAP_MAX_EXCLUDE_DATES} ISO-8601 dates (got {raw_dates!r})."
            )
        for item in raw_dates:
            holiday = _parse_iso_day(item)
            if holiday is None:
                raise RuleEvaluationError(
                    f"DATE_GAP params.exclude_dates: {item!r} is not an ISO-8601 "
                    "date (YYYY-MM-DD, ASCII digits, Gregorian calendar)."
                )
            exclude_dates.add(holiday)
    return raw_weekends, exclude_dates


def _date_gap_verdict(
    rows: Sequence[Any],
    run_id: str,
    rule: RuleConfig,
    table: DiscoveredTable,
    column: str,
    exclude_weekends: bool,
    exclude_dates: set[date],
) -> list[DQIssue]:
    """Compute the DATE_GAP issues from the fetched distinct days.

    Split out of :func:`_compile_date_gap` so the compiler reads as the check
    it is and the day-walk verdict lives in one place (S3776). The guards
    (empty, over-cap, non-date, span-cap) and the missing-day computation are
    the settled parity-1.3b semantics, unchanged.

    Args:
        rows: The distinct non-NULL day values, as fetched.
        run_id: The current run.
        rule: The rule being compiled.
        table: The target table.
        column: The target column.
        exclude_weekends: Drop Saturday and Sunday from the business-day count.
        exclude_dates: Named holidays to drop.

    Returns:
        The issues: empty when coverage is complete, one per guard or the
        missing-day finding.

    Example:
        issues = _date_gap_verdict(rows, "run-1", rule, table, "day", True, set())
    """
    if not rows:
        return [
            _issue(
                run_id,
                rule,
                table,
                column,
                message=(
                    f"DATE_GAP: '{table.table_name}.{column}' has no date values "
                    "(empty table or all NULL) -- coverage cannot be judged."
                ),
                evidence={"column": column},
            )
        ]
    if len(rows) > _DATE_GAP_MAX_SPAN_DAYS:
        return [
            _issue(
                run_id,
                rule,
                table,
                column,
                message=(
                    f"DATE_GAP: '{table.table_name}.{column}' holds more distinct "
                    f"dates than the bounded-walk cap of "
                    f"{_DATE_GAP_MAX_SPAN_DAYS} days -- refusing rather than "
                    "grinding an unbounded span."
                ),
                evidence={"column": column},
                severity="error",
            )
        ]
    parsed: list[date] = []
    for row in rows:
        day = _parse_date_gap_value(row[0])
        if day is None:
            return [
                _issue(
                    run_id,
                    rule,
                    table,
                    column,
                    message=(
                        f"DATE_GAP: '{table.table_name}.{column}' holds "
                        f"{row[0]!r}, which is not a date on this dialect; "
                        "coverage cannot be judged."
                    ),
                    evidence={"column": column},
                    severity="error",
                )
            ]
        parsed.append(day)
    first, last = min(parsed), max(parsed)
    span_days = (last - first).days + 1
    if span_days > _DATE_GAP_MAX_SPAN_DAYS:
        return [
            _issue(
                run_id,
                rule,
                table,
                column,
                message=(
                    f"DATE_GAP: '{table.table_name}.{column}' spans "
                    f"{span_days} days ({first.isoformat()} .. "
                    f"{last.isoformat()}), beyond the bounded-walk cap of "
                    f"{_DATE_GAP_MAX_SPAN_DAYS} days -- refusing rather than "
                    "walking an unbounded span."
                ),
                evidence={"column": column, "span_days": span_days},
                severity="error",
            )
        ]
    present = set(parsed)
    business, excluded = _date_gap_walk(first, last, exclude_weekends, exclude_dates)
    missing = [entry for entry in business if entry not in present]
    if not missing:
        return []
    preview = [entry.isoformat() for entry in missing[:_DATE_GAP_PREVIEW_LIMIT]]
    shown = ", ".join(preview)
    if len(missing) > len(preview):
        shown += f", +{len(missing) - len(preview)} more"
    issue = _issue(
        run_id,
        rule,
        table,
        column,
        message=(
            f"DATE_GAP: {len(missing)} business day(s) missing from "
            f"'{table.table_name}.{column}' coverage between "
            f"{first.isoformat()} and {last.isoformat()} (span {span_days} days, "
            f"{len(present)} present, {excluded} excluded). Earliest missing: "
            f"{shown}."
        ),
        evidence={
            "column": column,
            "span_start": first.isoformat(),
            "span_end": last.isoformat(),
            "span_days": span_days,
            "present_days": len(present),
            "excluded_days": excluded,
            "missing_business_days": len(missing),
            "missing_preview": preview,
        },
    )
    return _apply_thresholds(
        [issue],
        count=len(missing),
        # The denominator is the business days in the span: the one
        # table-level count expression that has one, so percent bounds
        # were never refused for this expression. Zero business days
        # means zero missing days, which returned before this call.
        total_rows=len(business),
        thresholds=rule.thresholds,
        base_severity=rule.severity,
    )


def _compile_date_gap(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    dialect: Dialect,
) -> _CompiledCheck:
    """Compile a DATE_GAP check: are business days missing from coverage?

    The settled semantics (parity 1.3b, owner-approved 2026-12-15): a gap
    is a **missing business day** inside the inclusive span
    ``[MIN(column), MAX(column)]``. ``params.exclude_weekends`` drops
    Saturday and Sunday from the business-day count; ``params.exclude_dates``
    drops named holidays (strict ISO-8601, bounded). The day *set* is
    fetched by one bounded statement — the dialect's own DISTINCT-with-limit
    composition — because the exclusion algebra must know which excluded
    days also carry rows: count-only semantics would report the
    plausible-but-different answer for a weekend-loaded table.

    Cost statement (AGENTS.md): one bounded statement per target — at most
    cap + 1 rows of one column — plus a day walk bounded by the cap, not
    by the table's row count. This is the one check whose verdict is
    computed from rows rather than from an aggregate row: its aggregate
    fields are degenerate and its verdict lives in ``rows_fetch``, which
    ``_decode_group`` runs under the same containment and retry as every
    other check.

    Args:
        run_id: The current run.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        dialect: Resolved dialect.

    Returns:
        The compiled check; its issues carry the column name.

    Raises:
        RuleEvaluationError: If the parameters do not describe a runnable
            check, or the dialect refuses to walk the column's type.

    Example:
        check = _compile_date_gap("run-1", rule, 0, table, dialect)
    """
    columns = _require_columns(rule, "column", table)
    if len(columns) != 1:
        raise RuleEvaluationError(
            f"DATE_GAP takes exactly one column in params.column, got {len(columns)}."
        )
    column = columns[0]

    raw_weekends, exclude_dates = _parse_date_gap_exclusions(rule)

    data_type = next((c.data_type for c in table.columns if c.column_name == column), "")
    if not dialect.supports_date_gap(data_type):
        raise RuleEvaluationError(
            f"DATE_GAP over '{column}' is not meaningful on {data_type} in this "
            "dialect: the coverage walk needs dates, and this engine refuses "
            "that type (PostgreSQL and SQL Server walk true date columns; "
            "SQLite walks orderable types and reports non-dates by name at "
            "verdict time)."
        )

    qualified_table = dialect.qualified_identifier(table.schema_name, table.table_name)
    quoted_column = dialect.quote_identifier(column)
    statement = dialect.bounded_distinct_select_sql(
        qualified_table,
        quoted_column,
        f"{quoted_column} IS NOT NULL",
        _DATE_GAP_MAX_SPAN_DAYS + 1,
    )

    def verdict(rows: Sequence[Any]) -> list[DQIssue]:
        return _date_gap_verdict(rows, run_id, rule, table, column, raw_weekends, exclude_dates)

    return _CompiledCheck(
        rule_index,
        table,
        column,
        qualified_table,
        (),
        (),
        _rows_only_decode,
        rows_fetch=_RowsFetch(statement, verdict),
    )


TABLE_LEVEL_EXPRESSIONS = frozenset(
    {
        "UNIQUE_TOGETHER",
        "FOREIGN_KEY",
        "CONDITIONAL_NOT_NULL",
        "ROW_COUNT_MATCH",
        "AGGREGATE_MATCH",
        "FRESHNESS",
        "ROW_COUNT",
        "SCHEMA_MATCH",
        "DATE_GAP",
        "COLUMN_ORDER",
        "TEMPORAL_WINDOW",
        "PARENT_COVERAGE",
        "SCHEMA_SPEC",
        "KEY_DIFF",
    }
)


def _require_columns(rule: RuleConfig, key: str, table: DiscoveredTable) -> tuple[str, ...]:
    """Read a list of column names from a rule and check they exist.

    Identifiers cannot be bound as parameters, so the only defence available
    is to refuse a name that is not a column of the table. Quoting alone
    would make an injected name harmless but would also let a typo reach the
    driver and fail mid-scan, reported as a database error rather than as the
    configuration mistake it is.

    Args:
        rule: The rule being compiled.
        key: Which parameter to read.
        table: The table the rule targets.

    Returns:
        The column names, in the order given.

    Raises:
        RuleEvaluationError: If the parameter is missing, empty, or names a
            column the table does not have.

    Example:
        columns = _require_columns(rule, "columns", table)
    """
    raw = rule.params.get(key)
    # A single column may be written as a bare string. Requiring a list for
    # `when_column: status` would be ceremony with no meaning behind it.
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list | tuple) or not raw:
        raise RuleEvaluationError(
            f"{rule.expression} requires params.{key} as a non-empty list of column names."
        )

    known = {column.column_name for column in table.columns}
    names = tuple(str(item) for item in raw)
    unknown = [name for name in names if name not in known]
    if unknown:
        raise RuleEvaluationError(
            f"{rule.expression} names column(s) {unknown} that '{table.table_name}' "
            f"does not have. Known columns: {sorted(known)}."
        )
    return names


def _fragment_unique_together(
    qualified_table: str, columns: tuple[str, ...], dialect: Dialect
) -> tuple[str, tuple[str, ...], tuple[Any, ...]]:
    """Return a one-row derived table counting duplicated column combinations.

    ``COUNT(DISTINCT a, b)`` is not portable -- PostgreSQL accepts a row
    constructor, SQLite and SQL Server do not -- so the combination is
    grouped instead and the groups with more than one row are counted.

    The count lives in a derived table in the ``FROM`` clause rather than in
    a scalar subquery in the ``SELECT`` list: a scalar subquery over
    ``SELECT ... FROM <table>`` returns **zero rows** when the table is
    empty (NEW-P), while an aggregate query always answers exactly one row.
    The check therefore pays for its own statement -- the shape
    ``_compile_reconciliation`` already uses -- and no longer rides in the
    column-level batch of the same table.

    Args:
        qualified_table: An already-quoted table reference.
        columns: The columns whose combination must be unique.
        dialect: Dialect used for quoting.

    Returns:
        The from clause, the expression reading its single value, and the
        binds (none: the grouping carries no literals).

    Example:
        from_clause, expressions, binds = _fragment_unique_together(
            '"t"', ("a", "b"), dialect
        )
    """
    quoted = ", ".join(dialect.quote_identifier(name) for name in columns)
    from_clause = (
        f"(SELECT COUNT(*) AS dqt_value FROM (SELECT {quoted} FROM {qualified_table} "
        f"GROUP BY {quoted} HAVING COUNT(*) > 1) AS dqt_duplicated) "
        f"AS dqt_unique_together"
    )
    return from_clause, ("dqt_unique_together.dqt_value",), ()


def _fragment_foreign_key(
    qualified_table: str,
    columns: tuple[str, ...],
    parent_table: str,
    parent_columns: tuple[str, ...],
    dialect: Dialect,
) -> tuple[str, tuple[str, ...], tuple[Any, ...]]:
    """Return a one-row derived table counting rows whose reference is unmatched.

    The same anti-join :mod:`dqt.sql.referential` uses for declared
    constraints, and it must get the same two things right: every column of
    the key joins at once, and a row whose own key is NULL is excluded
    before the parent side is examined. Nothing joins to NULL, so leaving
    them in counts every unset reference as broken.

    The count lives in a derived table in the ``FROM`` clause rather than in
    a scalar subquery in the ``SELECT`` list, for the reason
    :func:`_fragment_unique_together` documents: an empty child table must
    still answer one row (NEW-P), and only an aggregate query guarantees
    that. The check pays for its own statement.

    Args:
        qualified_table: An already-quoted child table reference.
        columns: The referencing columns.
        parent_table: An already-quoted parent table reference.
        parent_columns: The referenced columns, aligned by position.
        dialect: Dialect used for quoting.

    Returns:
        The from clause, the expression reading its single value, and the
        binds (none: the join carries no literals).

    Example:
        from_clause, expressions, binds = _fragment_foreign_key(
            '"orders"', ("customer_id",), '"customers"', ("id",), dialect
        )
    """
    if len(columns) != len(parent_columns):
        raise RuleEvaluationError(
            f"FOREIGN_KEY names {len(columns)} column(s) but "
            f"{len(parent_columns)} referenced column(s); they must correspond."
        )

    on_terms = " AND ".join(
        f"c.{dialect.quote_identifier(child)} = p.{dialect.quote_identifier(parent)}"
        for child, parent in zip(columns, parent_columns, strict=True)
    )
    present = " AND ".join(f"c.{dialect.quote_identifier(name)} IS NOT NULL" for name in columns)
    probe = f"p.{dialect.quote_identifier(parent_columns[0])}"
    from_clause = (
        f"(SELECT COUNT(*) AS dqt_value FROM {qualified_table} AS c "
        f"LEFT JOIN {parent_table} AS p ON {on_terms} "
        f"WHERE {present} AND {probe} IS NULL) AS dqt_foreign_key"
    )
    return from_clause, ("dqt_foreign_key.dqt_value",), ()


def _fragment_conditional_not_null(
    when_column: str, then_column: str, expected: Any, dialect: Dialect
) -> tuple[tuple[str, ...], tuple[Any, ...]]:
    """Return an aggregate counting rows that meet the condition but not the requirement.

    A plain ``SUM(CASE WHEN ...)``, so this one is an ordinary aggregate and
    shares the single pass with no subquery at all.

    Rows failing the condition contribute zero rather than being filtered.
    A ``WHERE`` here would silently narrow every other check sharing the
    statement -- the invariant this module is built on.

    Args:
        when_column: The column the condition tests.
        then_column: The column required to be present.
        expected: The value *when_column* must equal, bound as a parameter.
        dialect: Dialect used for quoting and placeholders.

    Returns:
        The expression and its binds.

    Example:
        expressions, binds = _fragment_conditional_not_null(
            "status", "shipped_at", "shipped", dialect
        )
    """
    when_quoted = dialect.quote_identifier(when_column)
    then_quoted = dialect.quote_identifier(then_column)
    placeholder = dialect.parameter_placeholder
    return (
        (
            f"SUM(CASE WHEN {when_quoted} = {placeholder} AND {then_quoted} IS NULL "
            "THEN 1 ELSE 0 END)",
        ),
        (expected,),
    )


def _filter_derived_table(
    rule: RuleConfig,
    expression: str,
    qualified_table: str,
    table: DiscoveredTable,
    dialect: Dialect,
) -> tuple[str, tuple[Any, ...]]:
    """Build the filtered derived table a row filter runs the aggregates in.

    Split out of :func:`_compile_check` so the filter discipline — refuse a
    filter on an expression whose shape cannot carry one, before the
    table-level dispatch misroutes it — lives in one place (S3776).

    Args:
        rule: The rule to compile.
        expression: The normalised expression keyword.
        qualified_table: The pre-qualified target table.
        table: The target table.
        dialect: Resolved dialect.

    Returns:
        The effective FROM (the derived table, or the plain table when there
        is no filter) and the filter's binds.

    Raises:
        RuleEvaluationError: If the expression does not take a filter in v1.

    Example:
        effective, binds = _filter_derived_table(rule, "NOT NULL", qt, table, dialect)
    """
    if rule.filter is None:
        return qualified_table, ()
    if expression not in _FILTERABLE_EXPRESSIONS:
        raise RuleEvaluationError(
            f"{expression} does not take a filter in v1: the filter runs a "
            "rule's aggregates inside a filtered derived table, and this "
            "expression's shape does not carry one (the table-level shapes "
            "need per-fragment integration; REFERENCE compares through "
            "qualified references a derived table does not carry). Supported "
            "with a filter: NOT NULL, UNIQUE, RANGE, REGEX, STRING_LENGTH, "
            "WHITESPACE, COLUMN_ORDER."
        )
    predicate, filter_binds = _filter_predicate(rule.filter, table, dialect)
    alias = dialect.quote_identifier("dqt_filtered")
    return f"(SELECT * FROM {qualified_table} WHERE {predicate}) AS {alias}", filter_binds


def _validate_sample_request(rule: RuleConfig, expression: str) -> None:
    """Validate params.sample_rows before the dispatch, by name.

    Split out of :func:`_compile_check` (S3776). ``sample_rows`` must be a
    boolean when given, and only the expressions whose violating rows are a
    single portable WHERE clause carry one; a table-level expression asking
    for samples is refused by name rather than misrouted.

    Args:
        rule: The rule to compile.
        expression: The normalised expression keyword.

    Raises:
        RuleEvaluationError: If ``sample_rows`` is not a boolean, or the
            expression does not support samples.

    Example:
        _validate_sample_request(rule, "NOT NULL")
    """
    wants_samples = rule.params.get("sample_rows")
    if wants_samples is None:
        return
    if not isinstance(wants_samples, bool):
        raise RuleEvaluationError(
            "params.sample_rows must be a boolean when given: the rule file "
            f"says true or it says nothing (got {wants_samples!r})."
        )
    if wants_samples and expression not in _SAMPLEABLE_EXPRESSIONS:
        raise RuleEvaluationError(
            f"{expression} does not support params.sample_rows: its verdict "
            "is about a table, not about rows, so there is no failing-row "
            "set to sample. Supported: NOT NULL, RANGE, "
            "CONDITIONAL_NOT_NULL, UNIQUE, REFERENCE, REGEX, STRING_LENGTH, "
            "WHITESPACE, COLUMN_ORDER, KEY_DIFF."
        )


def _compile_not_null_check(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    column_name: str,
    dialect: Dialect,
    quoted_column: str,
    effective_table: str,
    filter_binds: tuple[Any, ...],
) -> _CompiledCheck:
    """Compile a NOT NULL check: count the column's missing values.

    Split out of :func:`_compile_check` so each column-level expression's
    compile lives in one place (S3776). With ``params.sentinels`` (parity
    DQT-02) "missing" widens from NULLs to the rule's coded values, through
    the same shared predicate the sample and the quarantine move use; the
    no-sentinel path is byte-identical to before.

    Args:
        run_id: Pipeline run identifier.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        column_name: The target column.
        dialect: Resolved dialect.
        quoted_column: The quoted column name.
        effective_table: The FROM (possibly the filtered derived table).
        filter_binds: The filter's binds, ahead of the condition's.

    Returns:
        The compiled check, with its sample.

    Example:
        check = _compile_not_null_check("run-1", rule, 0, table, "email", dialect, qc, et, ())
    """
    sentinels = checked_sentinels(rule.params["sentinels"]) if "sentinels" in rule.params else ()
    expressions, binds = _fragment_not_null(quoted_column, sentinels, dialect)
    # The sample's placeholder order mirrors the statement's: the derived
    # table's filter binds come from the FROM clause, ahead of the
    # condition's -- and the condition now carries the sentinel binds.
    predicate, predicate_binds = coded_missing_predicate(quoted_column, sentinels, dialect)
    sample_statement, sample_binds = _maybe_sample(
        rule, dialect, effective_table, predicate, (*filter_binds, *predicate_binds)
    )

    def decode_not_null(values: Sequence[Any]) -> list[DQIssue]:
        total, missing = int(values[0]), int(values[1])
        if missing == 0:
            return []
        if sentinels:
            issue = _issue(
                run_id,
                rule,
                table,
                column_name,
                message=(
                    f"Column '{column_name}' in '{table.table_name}' has "
                    f"{missing} missing value(s) (NULL or coded sentinel) "
                    f"out of {total} total rows."
                ),
                evidence={"missing_count": missing, "total_rows": total},
            )
        else:
            issue = _issue(
                run_id,
                rule,
                table,
                column_name,
                message=(
                    f"Column '{column_name}' in '{table.table_name}' has "
                    f"{missing} NULL value(s) out of {total} total rows."
                ),
                evidence={"null_count": missing, "total_rows": total},
            )
        return _apply_thresholds(
            [issue],
            count=missing,
            total_rows=total,
            thresholds=rule.thresholds,
            base_severity=rule.severity,
        )

    return _CompiledCheck(
        rule_index,
        table,
        column_name,
        effective_table,
        expressions,
        binds,
        decode_not_null,
        sample_statement=sample_statement,
        sample_binds=sample_binds,
        filter_binds=filter_binds,
    )


def _compile_unique_check(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    column_name: str,
    dialect: Dialect,
    quoted_column: str,
    effective_table: str,
    filter_binds: tuple[Any, ...],
) -> _CompiledCheck:
    """Compile a UNIQUE check: count the duplicate group's "extra" rows.

    Split out of :func:`_compile_check` (S3776). The sample keeps every member
    of a duplicate group whose rank is > 1, so the sampled rows match the
    count; NULLs are excluded because the aggregate's COUNT(col) never saw
    them. The fragment, window, sample, and decode are unchanged.

    Args:
        run_id: Pipeline run identifier.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        column_name: The target column.
        dialect: Resolved dialect.
        quoted_column: The quoted column name.
        effective_table: The FROM (possibly the filtered derived table).
        filter_binds: The filter's binds.

    Returns:
        The compiled check, with its sample.

    Example:
        check = _compile_unique_check("run-1", rule, 0, table, "email", dialect, qc, et, ())
    """
    expressions, binds, used_approximation = _fragment_unique(
        quoted_column,
        dialect,
        approximate=bool(rule.params.get("approximate", False)),
    )

    # The sample extraction (parity 1.6c). The count is the number of "extra"
    # rows — COUNT(col) - COUNT(DISTINCT col). The window numbers each group's
    # members and the outer read keeps rank > 1, so the sampled rows match the
    # count in size. NULLs are excluded because the aggregate never saw them.
    projected = [dialect.quote_identifier(c.column_name) for c in table.columns]
    rank = dialect.quote_identifier("dqt_dup_rank")
    window_alias = dialect.quote_identifier("dqt_duplicates")
    ranked = (
        f"(SELECT {', '.join(projected)}, "
        f"ROW_NUMBER() OVER (PARTITION BY {quoted_column} "
        f"ORDER BY {quoted_column}) AS {rank} "
        f"FROM {effective_table} WHERE {quoted_column} IS NOT NULL) "
        f"AS {window_alias}"
    )
    sample_statement, sample_binds = _maybe_sample(
        rule,
        dialect,
        ranked,
        f"{window_alias}.{rank} > 1",
        filter_binds,
        columns=projected,
    )

    def decode_unique(values: Sequence[Any]) -> list[DQIssue]:
        total, duplicate_extra = int(values[0]), int(values[1] or 0)
        if duplicate_extra == 0:
            return []
        issue = _issue(
            run_id,
            rule,
            table,
            column_name,
            message=(
                f"Column '{column_name}' in '{table.table_name}' has "
                f"{duplicate_extra} extra duplicate value(s) "
                "(violates uniqueness)."
            ),
            evidence={
                "duplicate_extra_rows": duplicate_extra,
                "total_rows": total,
                # Present whether or not the caller asked, so a reader never
                # has to guess which kind of number this is.
                "approximate": used_approximation,
            },
        )
        return _apply_thresholds(
            [issue],
            count=duplicate_extra,
            total_rows=total,
            thresholds=rule.thresholds,
            base_severity=rule.severity,
        )

    return _CompiledCheck(
        rule_index,
        table,
        column_name,
        effective_table,
        expressions,
        binds,
        decode_unique,
        sample_statement=sample_statement,
        sample_binds=sample_binds,
        filter_binds=filter_binds,
    )


def _compile_range_check(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    column_name: str,
    dialect: Dialect,
    quoted_column: str,
    effective_table: str,
    filter_binds: tuple[Any, ...],
) -> _CompiledCheck:
    """Compile a RANGE check: count the values outside [min, max].

    Split out of :func:`_compile_check` (S3776). The bounds are bound
    parameters; the fragment, sample, and decode are unchanged.

    Args:
        run_id: Pipeline run identifier.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        column_name: The target column.
        dialect: Resolved dialect.
        quoted_column: The quoted column name.
        effective_table: The FROM (possibly the filtered derived table).
        filter_binds: The filter's binds, ahead of the range's.

    Returns:
        The compiled check, with its sample.

    Example:
        check = _compile_range_check("run-1", rule, 0, table, "age", dialect, qc, et, ())
    """
    min_val = rule.params.get("min")
    max_val = rule.params.get("max")
    expressions, binds = _fragment_range(quoted_column, dialect, min_val, max_val)
    range_condition, range_binds = _range_condition(quoted_column, dialect, min_val, max_val)
    sample_statement, sample_binds = _maybe_sample(
        rule, dialect, effective_table, range_condition, filter_binds + range_binds
    )

    def decode_range(values: Sequence[Any]) -> list[DQIssue]:
        total, out_of_range = int(values[0]), int(values[1] or 0)
        if out_of_range == 0:
            return []
        issue = _issue(
            run_id,
            rule,
            table,
            column_name,
            message=(
                f"Column '{column_name}' in '{table.table_name}' has "
                f"{out_of_range} value(s) outside range "
                f"[{min_val}, {max_val}] out of {total} total rows."
            ),
            evidence={
                "out_of_range_count": out_of_range,
                "total_rows": total,
                "min": min_val,
                "max": max_val,
            },
        )
        return _apply_thresholds(
            [issue],
            count=out_of_range,
            total_rows=total,
            thresholds=rule.thresholds,
            base_severity=rule.severity,
        )

    return _CompiledCheck(
        rule_index,
        table,
        column_name,
        effective_table,
        expressions,
        binds,
        decode_range,
        sample_statement=sample_statement,
        sample_binds=sample_binds,
        filter_binds=filter_binds,
    )


def _compile_string_length_check(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    column_name: str,
    dialect: Dialect,
    quoted_column: str,
    effective_table: str,
    filter_binds: tuple[Any, ...],
) -> _CompiledCheck:
    """Compile a STRING_LENGTH check: count values outside [min, max].

    Split out of :func:`_compile_check` so each column-level expression's
    compile lives in one place (S3776). The bounds are validated and bound
    as parameters; the fragment, the sample and any quarantine move share
    the one predicate, so their sets are the same rows by construction.

    Args:
        run_id: Pipeline run identifier.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        column_name: The target column.
        dialect: Resolved dialect.
        quoted_column: The quoted column name.
        effective_table: The FROM (possibly the filtered derived table).
        filter_binds: The filter's binds, ahead of the condition's.

    Returns:
        The compiled check, with its sample.

    Example:
        check = _compile_string_length_check("run-1", rule, 0, table, "code", dialect, qc, et, ())
    """
    min_val, max_val = checked_length_bounds(rule.params)
    expressions, binds = _fragment_string_length(quoted_column, dialect, min_val, max_val)
    condition, condition_binds = string_length_condition(quoted_column, dialect, min_val, max_val)
    sample_statement, sample_binds = _maybe_sample(
        rule, dialect, effective_table, condition, filter_binds + condition_binds
    )

    def decode_string_length(values: Sequence[Any]) -> list[DQIssue]:
        total, violations = int(values[0]), int(values[1] or 0)
        if violations == 0:
            return []
        issue = _issue(
            run_id,
            rule,
            table,
            column_name,
            message=(
                f"Column '{column_name}' in '{table.table_name}' has "
                f"{violations} value(s) outside length bounds "
                f"[{min_val}, {max_val}] out of {total} total rows."
            ),
            evidence={
                "length_violation_count": violations,
                "total_rows": total,
                "min": min_val,
                "max": max_val,
            },
        )
        return _apply_thresholds(
            [issue],
            count=violations,
            total_rows=total,
            thresholds=rule.thresholds,
            base_severity=rule.severity,
        )

    return _CompiledCheck(
        rule_index,
        table,
        column_name,
        effective_table,
        expressions,
        binds,
        decode_string_length,
        sample_statement=sample_statement,
        sample_binds=sample_binds,
        filter_binds=filter_binds,
    )


def _compile_whitespace_check(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    column_name: str,
    dialect: Dialect,
    quoted_column: str,
    effective_table: str,
    filter_binds: tuple[Any, ...],
) -> _CompiledCheck:
    """Compile a WHITESPACE check: count values failing the mode.

    Split out of :func:`_compile_check` (S3776). The mode is validated
    against the closed set before any query runs; the predicate, the sample
    and any quarantine move are the same rows by construction.

    Args:
        run_id: Pipeline run identifier.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        column_name: The target column.
        dialect: Resolved dialect.
        quoted_column: The quoted column name.
        effective_table: The FROM (possibly the filtered derived table).
        filter_binds: The filter's binds, ahead of the condition's.

    Returns:
        The compiled check, with its sample.

    Example:
        check = _compile_whitespace_check("run-1", rule, 0, table, "code", dialect, qc, et, ())
    """
    mode = rule.params.get("mode")
    expressions, binds = _fragment_whitespace(quoted_column, dialect, mode)
    condition, condition_binds = whitespace_condition(quoted_column, dialect, mode)
    sample_statement, sample_binds = _maybe_sample(
        rule, dialect, effective_table, condition, filter_binds + condition_binds
    )

    def decode_whitespace(values: Sequence[Any]) -> list[DQIssue]:
        total, violations = int(values[0]), int(values[1] or 0)
        if violations == 0:
            return []
        issue = _issue(
            run_id,
            rule,
            table,
            column_name,
            message=(
                f"Column '{column_name}' in '{table.table_name}' has "
                f"{violations} value(s) failing the '{mode}' whitespace mode "
                f"out of {total} total rows."
            ),
            evidence={
                "whitespace_violation_count": violations,
                "total_rows": total,
                "mode": mode,
            },
        )
        return _apply_thresholds(
            [issue],
            count=violations,
            total_rows=total,
            thresholds=rule.thresholds,
            base_severity=rule.severity,
        )

    return _CompiledCheck(
        rule_index,
        table,
        column_name,
        effective_table,
        expressions,
        binds,
        decode_whitespace,
        sample_statement=sample_statement,
        sample_binds=sample_binds,
        filter_binds=filter_binds,
    )


#: The closed set of AGGREGATE_RANGE functions: the aggregates whose value
# is a single number a bound can judge. COUNT is deliberately absent -- a
# row count is ROW_COUNT's verdict, not an aggregate bound.
_AGGREGATE_FUNCS = frozenset({"AVG", "SUM", "MIN", "MAX"})

#: The closed set of MONOTONIC directions, and the comparison each one
# turns into: a row violates when it moves against the direction relative
# to its predecessor (the LAG value). Non-strict directions admit ties;
# strict ones do not.
_MONOTONIC_COMPARISONS: dict[str, str] = {
    "increasing": "<",
    "strictly_increasing": "<=",
    "decreasing": ">",
    "strictly_decreasing": ">=",
}


def _compile_aggregate_range(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    column_name: str,
    dialect: Dialect,
    quoted_column: str,
) -> _CompiledCheck:
    """Compile an AGGREGATE_RANGE check: is the aggregate within [min, max]?

    The aggregate rides the table's shared query shape -- one statement,
    one scan -- and the verdict is a single finding, not a count: an
    expression that produces no violation count has nothing to ladder, so
    ``thresholds`` on this expression is refused by name (the guard in
    :func:`_compile_check`). An empty table or an all-NULL column makes
    the aggregate NULL, and that is a **named finding**, never a silent
    pass: the NEW-P lesson FRESHNESS established, kept here.

    Args:
        run_id: Pipeline run identifier.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        column_name: The target column.
        dialect: Resolved dialect.
        quoted_column: The quoted column name.

    Returns:
        The compiled check.

    Raises:
        RuleEvaluationError: If the parameters do not describe a runnable
            check, or the dialect refuses the aggregate over the column's
            type.

    Example:
        check = _compile_aggregate_range("run-1", rule, 0, table, "amount", dialect, qc)
    """
    raw_func = rule.params.get("func")
    func = raw_func.strip().upper() if isinstance(raw_func, str) else ""
    if func not in _AGGREGATE_FUNCS:
        raise RuleEvaluationError(
            f"AGGREGATE_RANGE requires params.func from the closed set "
            f"({', '.join(sorted(_AGGREGATE_FUNCS))}), got {raw_func!r}."
        )
    min_val = rule.params.get("min")
    max_val = rule.params.get("max")
    for name, value in (("min", min_val), ("max", max_val)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int | float)):
            raise RuleEvaluationError(
                f"AGGREGATE_RANGE params.{name} must be a number (or absent), got {value!r}."
            )
    if min_val is None and max_val is None:
        raise RuleEvaluationError(
            "AGGREGATE_RANGE requires at least one of params.min or params.max."
        )
    if min_val is not None and max_val is not None and min_val > max_val:
        raise RuleEvaluationError(
            f"AGGREGATE_RANGE params.min ({min_val}) is above params.max ({max_val}): "
            "no aggregate can satisfy both."
        )

    data_type = next((c.data_type for c in table.columns if c.column_name == column_name), "")
    supported = (
        dialect.supports_mean(data_type)
        if func in ("AVG", "SUM")
        else dialect.supports_min_max(data_type)
    )
    if not supported:
        raise RuleEvaluationError(
            f"AGGREGATE_RANGE over '{column_name}' is not meaningful on {data_type} "
            f"in this dialect: {func} is refused over this type."
        )

    qualified_table = dialect.qualified_identifier(table.schema_name, table.table_name)
    aggregate = f"{func}({quoted_column})"
    placeholder = dialect.parameter_placeholder
    if min_val is not None and max_val is not None:
        flag = (
            f"CASE WHEN {aggregate} < {placeholder} OR {aggregate} > {placeholder} "
            "THEN 1 ELSE 0 END"
        )
        binds: tuple[Any, ...] = (min_val, max_val)
    elif min_val is not None:
        flag = f"CASE WHEN {aggregate} < {placeholder} THEN 1 ELSE 0 END"
        binds = (min_val,)
    else:
        flag = f"CASE WHEN {aggregate} > {placeholder} THEN 1 ELSE 0 END"
        binds = (max_val,)

    def decode_aggregate_range(values: Sequence[Any]) -> list[DQIssue]:
        total, out_of_bounds, aggregate_value = int(values[0]), int(values[1] or 0), values[2]
        if aggregate_value is None:
            return [
                _issue(
                    run_id,
                    rule,
                    table,
                    column_name,
                    message=(
                        f"AGGREGATE_RANGE: '{table.table_name}.{column_name}' {func}() "
                        "returned no value (empty table or all NULL) -- a named finding, "
                        "not a silent pass."
                    ),
                    evidence={
                        "column": column_name,
                        "func": func,
                        "aggregate_value": None,
                        "min": min_val,
                        "max": max_val,
                        "total_rows": total,
                    },
                )
            ]
        if out_of_bounds == 0:
            return []
        return [
            _issue(
                run_id,
                rule,
                table,
                column_name,
                message=(
                    f"AGGREGATE_RANGE: '{table.table_name}.{column_name}' {func} is "
                    f"{aggregate_value}, outside [{min_val}, {max_val}]."
                ),
                evidence={
                    "column": column_name,
                    "func": func,
                    "aggregate_value": _json_safe_evidence_value(aggregate_value),
                    "min": min_val,
                    "max": max_val,
                    "total_rows": total,
                },
            )
        ]

    return _CompiledCheck(
        rule_index,
        table,
        column_name,
        qualified_table,
        (_COUNT_STAR_SQL, flag, aggregate),
        binds,
        decode_aggregate_range,
    )


def _compile_monotonic(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    column_name: str,
    dialect: Dialect,
    quoted_column: str,
) -> _CompiledCheck:
    """Compile a MONOTONIC check: does the column ascend/descend?

    One window function over a derived table -- ``LAG(column) OVER (ORDER
    BY order_column)`` -- and one aggregate pass: a row violates when it
    moves against the direction relative to its predecessor. NULLs are
    skipped cleanly (the comparison against NULL is UNKNOWN, and the
    predicate's own ``prev IS NOT NULL`` guard keeps the first row out);
    the counted set is the sampled... there is no sample: moving rows
    would move the order, so quarantine refuses this expression by name,
    and the filter/sample knobs are refused by the same guards that refuse
    them elsewhere.

    Args:
        run_id: Pipeline run identifier.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        column_name: The target column.
        dialect: Resolved dialect.
        quoted_column: The quoted column name.

    Returns:
        The compiled check.

    Raises:
        RuleEvaluationError: If ``params.order_by`` is missing or is not a
            column of the target table, or ``params.direction`` is outside
            the closed set. An injection string is not a column, and says
            so.

    Example:
        check = _compile_monotonic("run-1", rule, 0, table, "amount", dialect, qc)
    """
    raw_order_by = rule.params.get("order_by")
    if not isinstance(raw_order_by, str) or not raw_order_by.strip():
        raise RuleEvaluationError(
            "MONOTONIC requires params.order_by: the column whose order defines the "
            f"sequence (got {raw_order_by!r})."
        )
    known_columns = {c.column_name for c in table.columns}
    if raw_order_by not in known_columns:
        raise RuleEvaluationError(
            f"MONOTONIC params.order_by {raw_order_by!r} is not a column of "
            f"'{table.table_name}'. Known columns: {sorted(known_columns)}."
        )
    raw_direction = rule.params.get("direction")
    if not isinstance(raw_direction, str) or raw_direction not in _MONOTONIC_COMPARISONS:
        raise RuleEvaluationError(
            f"MONOTONIC requires params.direction from the closed set "
            f"({', '.join(sorted(_MONOTONIC_COMPARISONS))}), got {raw_direction!r}."
        )

    qualified_table = dialect.qualified_identifier(table.schema_name, table.table_name)
    quoted_order_by = dialect.quote_identifier(raw_order_by)
    previous_alias = dialect.quote_identifier("dqt_prev")
    table_alias = dialect.quote_identifier("dqt_monotonic")
    from_clause = (
        f"(SELECT {quoted_column}, LAG({quoted_column}) OVER (ORDER BY {quoted_order_by}) "
        f"AS {previous_alias} FROM {qualified_table}) AS {table_alias}"
    )
    comparison = _MONOTONIC_COMPARISONS[raw_direction]
    condition = f"{previous_alias} IS NOT NULL AND {quoted_column} {comparison} {previous_alias}"

    def decode_monotonic(values: Sequence[Any]) -> list[DQIssue]:
        total, violations = int(values[0]), int(values[1] or 0)
        if violations == 0:
            return []
        issue = _issue(
            run_id,
            rule,
            table,
            column_name,
            message=(
                f"Column '{column_name}' in '{table.table_name}' has {violations} "
                f"out-of-order value(s) for {raw_direction} (ordered by "
                f"'{raw_order_by}') out of {total} total rows."
            ),
            evidence={
                "monotonic_violation_count": violations,
                "total_rows": total,
                "order_by": raw_order_by,
                "direction": raw_direction,
            },
        )
        return _apply_thresholds(
            [issue],
            count=violations,
            total_rows=total,
            thresholds=rule.thresholds,
            base_severity=rule.severity,
        )

    return _CompiledCheck(
        rule_index,
        table,
        column_name,
        from_clause,
        (_COUNT_STAR_SQL, f"SUM(CASE WHEN {condition} THEN 1 ELSE 0 END)"),
        (),
        decode_monotonic,
    )


def _compile_regex_check(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    column_name: str,
    dialect: Dialect,
    quoted_column: str,
    effective_table: str,
    filter_binds: tuple[Any, ...],
    connection_config: ConnectionConfig | None,
) -> _CompiledCheck:
    """Compile a REGEX check: count the values not matching the pattern.

    Split out of :func:`_compile_check` (S3776). The dialect's own match
    predicate is asked twice with the same inputs — the aggregate's CASE wraps
    it, the sample's WHERE is it — so the two cannot drift. The fragment,
    sample, and decode are unchanged.

    Args:
        run_id: Pipeline run identifier.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        column_name: The target column.
        dialect: Resolved dialect.
        quoted_column: The quoted column name.
        effective_table: The FROM (possibly the filtered derived table).
        filter_binds: The filter's binds, ahead of the pattern's.
        connection_config: The DSN for capability-probing dialects.

    Returns:
        The compiled check, with its sample.

    Raises:
        RuleEvaluationError: If ``params.pattern`` is missing or empty.

    Example:
        check = _compile_regex_check("run-1", rule, 0, table, "email", dialect, qc, et, (), cfg)
    """
    pattern = rule.params.get("pattern")
    if not pattern:
        raise RuleEvaluationError("regex rule requires params.pattern.")
    expressions, binds = _fragment_regex(quoted_column, dialect, str(pattern), connection_config)
    # The sample extraction (parity 1.6c): the dialect's own match predicate,
    # asked of the dialect twice with the same inputs. The placeholder order
    # mirrors the statement: the filtered derived table's binds come from the
    # FROM clause, ahead of the predicate's.
    sample_statement, sample_binds = _maybe_sample(
        rule,
        dialect,
        effective_table,
        dialect.regex_not_matching_predicate(quoted_column, str(pattern), connection_config),
        filter_binds + (str(pattern),),
    )

    def decode_regex(values: Sequence[Any]) -> list[DQIssue]:
        total, non_matching = int(values[0]), int(values[1] or 0)
        if non_matching == 0:
            return []
        issue = _issue(
            run_id,
            rule,
            table,
            column_name,
            message=(
                f"Column '{column_name}' in '{table.table_name}' has "
                f"{non_matching} value(s) not matching pattern "
                f"'{pattern}' out of {total} total rows."
            ),
            evidence={
                "non_matching_count": non_matching,
                "total_rows": total,
                "pattern": pattern,
            },
        )
        return _apply_thresholds(
            [issue],
            count=non_matching,
            total_rows=total,
            thresholds=rule.thresholds,
            base_severity=rule.severity,
        )

    return _CompiledCheck(
        rule_index,
        table,
        column_name,
        effective_table,
        expressions,
        binds,
        decode_regex,
        sample_statement=sample_statement,
        sample_binds=sample_binds,
        filter_binds=filter_binds,
    )


def _compile_reference_check(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    column_name: str,
    dialect: Dialect,
    qualified_table: str,
) -> _CompiledCheck:
    """Compile a REFERENCE check: count the values absent from a reference set.

    Split out of :func:`_compile_check` (S3776). The fragment is the rule
    engine's own ``unmatched_count_fragment``, so the moved set is the counted
    set by construction. A joined check pays its own scan (the join changes
    which rows the other aggregates would see). The fragment, sample, and
    decode are unchanged.

    Args:
        run_id: Pipeline run identifier.
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        column_name: The target column.
        dialect: Resolved dialect.
        qualified_table: The pre-qualified target table.

    Returns:
        The compiled check, with its sample and the join's FROM.

    Example:
        check = _compile_reference_check("run-1", rule, 0, table, "city", dialect, qt)
    """
    reference = reference_set_from_params(rule.params)
    normalized = bool(rule.params.get("normalize_persian", False))
    fragment = unmatched_count_fragment(
        dialect,
        table.schema_name,
        table.table_name,
        column_name,
        reference,
        normalize_persian=normalized,
    )

    def decode_reference(values: Sequence[Any]) -> list[DQIssue]:
        checked_rows, unmatched = int(values[0]), int(values[1] or 0)
        if unmatched == 0:
            return []
        issue = _issue(
            run_id,
            rule,
            table,
            column_name,
            message=(
                f"Column '{column_name}' in '{table.table_name}' has "
                f"{unmatched} value(s) absent from its reference set, "
                f"out of {checked_rows} non-NULL value(s) checked."
            ),
            evidence={
                "unmatched_count": unmatched,
                "checked_rows": checked_rows,
                # Present whether or not folding was asked for, so a reader
                # never has to guess whether two spellings of one word were
                # treated as one value.
                "normalized": normalized,
            },
        )
        return _apply_thresholds(
            [issue],
            # REFERENCE's denominator is the non-NULL checked count, not the
            # table's rows: NULLs are not checked, so they are not in the
            # population a percent of means.
            count=unmatched,
            total_rows=checked_rows,
            thresholds=rule.thresholds,
            base_severity=rule.severity,
        )

    # The sample extraction (parity 1.6c): the fragment carries the violation
    # condition it was built with, so the sampled rows and the counted rows
    # cannot drift apart. The projection is explicit because a table reference's
    # join carries the reference value column, and ``*`` would smuggle it in.
    sample_columns = [dialect.quote_identifier(c.column_name) for c in table.columns]
    sample_statement, sample_binds = _maybe_sample(
        rule,
        dialect,
        f"{qualified_table}{fragment.join_clause or ''}",
        fragment.violation_condition,
        fragment.binds,
        columns=sample_columns,
    )

    # A joined check cannot share a query: the join changes which rows the
    # other aggregates would see. It pays its own scan, and says so.
    return _CompiledCheck(
        rule_index,
        table,
        column_name,
        f"{qualified_table}{fragment.join_clause or ''}",
        fragment.expressions,
        fragment.binds,
        decode_reference,
        sample_statement=sample_statement,
        sample_binds=sample_binds,
    )


def _compile_check(
    run_id: str,
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    column_name: str | None,
    dialect: Dialect,
    discovered: Sequence[DiscoveredTable],
    connection_config: ConnectionConfig | None = None,
    reference_connections: dict[str, ConnectionConfig] | None = None,
) -> _CompiledCheck:
    """Compile one rule against one column into shareable aggregates.

    Args:
        run_id: Pipeline run identifier.
        rule: The rule to compile.
        rule_index: Position of *rule* in the run, kept so its verdicts can
            be attributed back after the work is regrouped by table.
        table: The target table.
        column_name: The target column.
        dialect: Resolved :class:`~dqt.sql.dialects.base.Dialect`.
        discovered: The run's discovered tables, so ``SCHEMA_MATCH`` can
            resolve its reference without a query.
        connection_config: The DSN the run will connect with, passed to
            the dialects that probe server capability while compiling
            (SQL Server's ``regex``). Optional and dialect-agnostic: the
            engine never branches on dialect name to decide.

    Returns:
        The compiled check.

    Raises:
        ValueError: If the rule's parameters do not describe a runnable
            check. Raised here, before any query, so a misconfigured rule is
            reported as itself rather than as a driver error.

    Example:
        check = _compile_check(run_id, rule, 0, table, "email", dialect, discovered)
    """
    qualified_table = dialect.qualified_identifier(table.schema_name, table.table_name)
    expression = rule.expression.strip().upper()

    # A thresholds ladder tiers a violation count; an expression that produces
    # no count has nothing to ladder. Silently ignoring the key would repeat
    # NEW-Q, so it is refused by name — and every non-count expression has
    # its own knob, which the message points at.
    if rule.thresholds is not None and expression not in COUNT_BASED_EXPRESSIONS:
        raise RuleEvaluationError(
            f"{expression} does not take thresholds: it produces no violation count "
            "to ladder. Its own knob is the threshold — FRESHNESS takes max_age + "
            "unit, ROW_COUNT takes min/max, SCHEMA_MATCH compares shapes, and "
            "ROW_COUNT_MATCH/AGGREGATE_MATCH take tolerance/tolerance_percent."
        )

    # params.sentinels extends exactly one expression's missing-value
    # predicate. Carried on any other it would be silently ignored -- the
    # NEW-Q pattern -- so it is refused by name, before any dispatch.
    if "sentinels" in rule.params and expression != _NOT_NULL_EXPRESSION:
        raise RuleEvaluationError(
            "params.sentinels is valid only on NOT NULL: it extends the "
            "missing-value predicate with coded values, and no other "
            "expression's verdict is a count of missing values."
        )

    # A row filter runs the rule's aggregates inside a filtered derived
    # table. The refusal is checked before the table-level dispatch, so a
    # table-level expression with a filter is refused by name rather than
    # misrouted; the derived-table construction serves the column-level
    # branches, which quote columns bare and run unchanged inside it.
    effective_table, filter_binds = _filter_derived_table(
        rule, expression, qualified_table, table, dialect
    )

    # params.sample_rows is checked before the dispatch, by name.
    _validate_sample_request(rule, expression)

    # A segmented check (parity DQT-08) evaluates one count-based rule per
    # group in one GROUP BY pass. Intercepted before the per-expression
    # dispatch — column-level or table-level — because the segmented path
    # serves every groupable expression with the same two-statement shape,
    # and the derived table plus the filter's binds are already in hand.
    # The reconciliation pair is excluded: its group_by means something else
    # (a per-group reconciliation, parity DQT-09), dispatched just below.
    if rule.group_by and expression not in ("ROW_COUNT_MATCH", "AGGREGATE_MATCH"):
        return _compile_segmented_check(
            rule,
            rule_index,
            table,
            column_name,
            dialect,
            effective_table,
            filter_binds,
            connection_config,
        )

    # The reconciliation pair (parity DQT-09) is dispatched here, before the
    # table-level dispatch, because the pair-fetch path needs the run's
    # connection and the named reference connections in hand. A grouped,
    # cross-connection or filtered reconciliation goes through
    # _compile_pair_fetch; the plain scalar same-connection case keeps the
    # proven CROSS JOIN of _compile_reconciliation.
    if expression in ("ROW_COUNT_MATCH", "AGGREGATE_MATCH"):
        if (
            rule.group_by
            or "reference_connection" in rule.params
            or "source_filter" in rule.params
            or "reference_filter" in rule.params
        ):
            return _compile_pair_fetch(
                run_id,
                rule,
                rule_index,
                table,
                dialect,
                expression,
                connection_config,
                reference_connections or {},
            )
        return _compile_reconciliation(run_id, rule, rule_index, table, dialect, expression)

    # COLUMN_ORDER is table-scoped (one target per table, columns named in
    # params) but filterable: its predicate quotes columns bare and runs
    # unchanged inside the filtered derived table, exactly like the
    # column-level branches -- so it is intercepted here, with the derived
    # table and the filter's binds in hand, instead of routed to
    # _compile_table_check, which carries neither.
    if expression == "COLUMN_ORDER":
        return _compile_column_order_check(
            run_id, rule, rule_index, table, dialect, effective_table, filter_binds
        )

    # Dispatched before the column is quoted, because a table-level check has
    # no column and quoting None is not a question with an answer.
    if expression in TABLE_LEVEL_EXPRESSIONS:
        return _compile_table_check(
            run_id, rule, rule_index, table, dialect, expression, discovered
        )

    # Everything past the dispatch above is column-level, so a missing column
    # is not a user's mistake -- it means an expression was added to
    # TABLE_LEVEL_EXPRESSIONS without a branch in _compile_table_check, and
    # saying so is more useful than a None reaching the quoting path.
    if column_name is None:
        raise RuleEvaluationError(
            f"{rule.expression!r} was compiled without a column but is not handled as a "
            "table-level expression. This is a DQT bug, not a configuration mistake."
        )

    quoted_column = dialect.quote_identifier(column_name)

    if expression == _NOT_NULL_EXPRESSION:
        return _compile_not_null_check(
            run_id,
            rule,
            rule_index,
            table,
            column_name,
            dialect,
            quoted_column,
            effective_table,
            filter_binds,
        )

    if expression == "UNIQUE":
        return _compile_unique_check(
            run_id,
            rule,
            rule_index,
            table,
            column_name,
            dialect,
            quoted_column,
            effective_table,
            filter_binds,
        )

    if expression == "RANGE":
        return _compile_range_check(
            run_id,
            rule,
            rule_index,
            table,
            column_name,
            dialect,
            quoted_column,
            effective_table,
            filter_binds,
        )

    if expression == "REGEX":
        return _compile_regex_check(
            run_id,
            rule,
            rule_index,
            table,
            column_name,
            dialect,
            quoted_column,
            effective_table,
            filter_binds,
            connection_config,
        )

    if expression == "REFERENCE":
        return _compile_reference_check(
            run_id, rule, rule_index, table, column_name, dialect, qualified_table
        )

    if expression == "STRING_LENGTH":
        return _compile_string_length_check(
            run_id,
            rule,
            rule_index,
            table,
            column_name,
            dialect,
            quoted_column,
            effective_table,
            filter_binds,
        )

    if expression == "WHITESPACE":
        return _compile_whitespace_check(
            run_id,
            rule,
            rule_index,
            table,
            column_name,
            dialect,
            quoted_column,
            effective_table,
            filter_binds,
        )

    if expression == "AGGREGATE_RANGE":
        return _compile_aggregate_range(
            run_id, rule, rule_index, table, column_name, dialect, quoted_column
        )

    if expression == "MONOTONIC":
        return _compile_monotonic(
            run_id, rule, rule_index, table, column_name, dialect, quoted_column
        )

    def decode_unknown(_: Sequence[Any]) -> list[DQIssue]:
        return [
            _issue(
                run_id,
                rule,
                table,
                column_name,
                message=(
                    f"Rule '{rule.name}' uses unknown expression "
                    f"'{rule.expression}'. No evaluation was performed."
                ),
                evidence={"expression": rule.expression},
                severity="error",
            )
        ]

    # No expressions, so an unknown rule costs nothing and still reports
    # itself. Passing quietly would be the one unacceptable outcome.
    return _CompiledCheck(rule_index, table, column_name, qualified_table, (), (), decode_unknown)


def _group_by_refusal(expression: str) -> str:
    """The named refusal for ``group_by`` on an expression that cannot segment.

    Args:
        expression: The normalised expression keyword.

    Returns:
        The refusal message, naming the expression and the supported set.

    Example:
        message = _group_by_refusal("SCHEMA_MATCH")
    """
    return (
        f"{expression} does not take group_by: a segmented check evaluates a "
        "per-group violation count in one GROUP BY pass, and this expression's "
        "verdict is not that shape. Supported with group_by: NOT NULL, UNIQUE, "
        "RANGE, REGEX, CONDITIONAL_NOT_NULL, COLUMN_ORDER, ROW_COUNT, "
        "STRING_LENGTH, WHITESPACE. FRESHNESS is excluded on purpose — its "
        "verdict compares each group's newest timestamp against now in Python "
        "(the engines disagree on date arithmetic), so an exact grouped total "
        "would need every group's newest value on the client — the unbounded "
        "group set this feature forbids — or engine-specific date arithmetic "
        "in SQL."
    )


def _checked_group_columns(rule: RuleConfig, table: DiscoveredTable) -> tuple[str, ...]:
    """Return the rule's ``group_by`` columns, checked against the table.

    The non-empty-string and four-column bounds are the model's (see
    :class:`~dqt.common.models.RuleConfig`); this adds the one check only the
    compile phase can make — every column exists on the target table. An
    identifier cannot be bound, so a name the table does not have is refused
    here rather than quoted into a ``GROUP BY`` and left to fail mid-scan.

    Args:
        rule: The rule being compiled.
        table: The target table.

    Returns:
        The group columns, in the order given.

    Raises:
        RuleEvaluationError: If a column is not one of the table's.

    Example:
        columns = _checked_group_columns(rule, table)
    """
    columns = tuple(rule.group_by)
    known = {column.column_name for column in table.columns}
    unknown = [name for name in columns if name not in known]
    if unknown:
        raise RuleEvaluationError(
            f"{rule.expression} group_by names column(s) {unknown} that "
            f"'{table.table_name}' does not have. Known columns: {sorted(known)}."
        )
    return columns


def _segmented_predicate(
    expression: str,
    rule: RuleConfig,
    table: DiscoveredTable,
    column_name: str | None,
    dialect: Dialect,
    connection_config: ConnectionConfig | None,
) -> tuple[str, tuple[Any, ...]]:
    """The per-row violation predicate for a groupable predicate expression.

    The same predicate the ungrouped check's ``SUM(CASE ...)`` aggregate wraps,
    asked of the same shared builders, so a segmented count and an ungrouped
    count name the same rows. Column-level expressions always carry a column
    (the target loop yields one per column), so the cast records an invariant
    the caller enforces.

    Args:
        expression: The normalised expression keyword.
        rule: The rule being compiled.
        table: The target table.
        column_name: The target column, for the column-level expressions.
        dialect: Resolved dialect.
        connection_config: The DSN for capability-probing dialects (REGEX).

    Returns:
        The predicate body and its bind values.

    Raises:
        RuleEvaluationError: If the expression's parameters are invalid.

    Example:
        predicate, binds = _segmented_predicate("NOT NULL", rule, table, "email", dialect, cfg)
    """
    if expression == _NOT_NULL_EXPRESSION:
        sentinels = (
            checked_sentinels(rule.params["sentinels"]) if "sentinels" in rule.params else ()
        )
        quoted = dialect.quote_identifier(cast(str, column_name))
        return coded_missing_predicate(quoted, sentinels, dialect)
    if expression == "RANGE":
        quoted = dialect.quote_identifier(cast(str, column_name))
        return _range_condition(quoted, dialect, rule.params.get("min"), rule.params.get("max"))
    if expression == "REGEX":
        pattern = rule.params.get("pattern")
        if not pattern:
            raise RuleEvaluationError("regex rule requires params.pattern.")
        quoted = dialect.quote_identifier(cast(str, column_name))
        predicate = dialect.regex_not_matching_predicate(quoted, str(pattern), connection_config)
        return predicate, (str(pattern),)
    if expression == "CONDITIONAL_NOT_NULL":
        when_column = _require_columns(rule, "when_column", table)
        then_column = _require_columns(rule, "then_column", table)
        if "when_equals" not in rule.params:
            raise RuleEvaluationError("CONDITIONAL_NOT_NULL requires params.when_equals.")
        expected = rule.params["when_equals"]
        predicate = (
            f"{dialect.quote_identifier(when_column[0])} = {dialect.parameter_placeholder} "
            f"AND {dialect.quote_identifier(then_column[0])} IS NULL"
        )
        return predicate, (expected,)
    if expression == "COLUMN_ORDER":
        left = _require_columns(rule, "left_column", table)
        right = _require_columns(rule, "right_column", table)
        if len(left) != 1 or len(right) != 1:
            raise RuleEvaluationError(
                "COLUMN_ORDER takes exactly one column in params.left_column and "
                f"params.right_column (got {len(left)} and {len(right)})."
            )
        if left[0] == right[0]:
            raise RuleEvaluationError(
                "COLUMN_ORDER params.left_column and params.right_column must differ "
                f"(both are '{left[0]}')."
            )
        sql_op = checked_operator(rule.params.get("op"))
        predicate = column_order_condition(
            dialect.quote_identifier(left[0]), dialect.quote_identifier(right[0]), sql_op
        )
        return predicate, ()
    if expression == "STRING_LENGTH":
        min_val, max_val = checked_length_bounds(rule.params)
        quoted = dialect.quote_identifier(cast(str, column_name))
        return string_length_condition(quoted, dialect, min_val, max_val)
    if expression == "WHITESPACE":
        quoted = dialect.quote_identifier(cast(str, column_name))
        return whitespace_condition(quoted, dialect, rule.params.get("mode"))
    raise RuleEvaluationError(f"{expression} does not take group_by.")


def _segmented_violations(
    expression: str,
    rule: RuleConfig,
    table: DiscoveredTable,
    column_name: str | None,
    dialect: Dialect,
    connection_config: ConnectionConfig | None,
) -> tuple[str, tuple[Any, ...]]:
    """The per-group violations expression and its binds, for one expression.

    Evaluated inside the grouped subquery's SELECT list, beside
    ``COUNT(*) AS group_rows``. The predicate family sums the shared
    per-row predicate per group; UNIQUE is the per-group distinct-count
    difference; ROW_COUNT is each group's count judged against its bounds,
    measured as the deviation (rows below the minimum or above the maximum).

    Args:
        expression: The normalised expression keyword.
        rule: The rule being compiled.
        table: The target table.
        column_name: The target column, for the column-level expressions.
        dialect: Resolved dialect.
        connection_config: The DSN for capability-probing dialects (REGEX).

    Returns:
        The violations SQL expression and its bind values.

    Raises:
        RuleEvaluationError: If the expression is not groupable or its
            parameters are invalid.

    Example:
        expr, binds = _segmented_violations("NOT NULL", rule, table, "email", dialect, cfg)
    """
    if expression in _GROUPABLE_PREDICATE_EXPRESSIONS:
        predicate, binds = _segmented_predicate(
            expression, rule, table, column_name, dialect, connection_config
        )
        return f"SUM(CASE WHEN {predicate} THEN 1 ELSE 0 END)", binds
    if expression == "UNIQUE":
        quoted = dialect.quote_identifier(cast(str, column_name))
        return f"COUNT({quoted}) - COUNT(DISTINCT {quoted})", ()
    if expression == "ROW_COUNT":
        minimum = rule.params.get("min")
        maximum = rule.params.get("max")
        _validate_row_count_range(minimum, maximum)
        placeholder = dialect.parameter_placeholder
        if minimum is not None and maximum is not None:
            return (
                f"CASE WHEN COUNT(*) < {placeholder} THEN {placeholder} - COUNT(*) "
                f"WHEN COUNT(*) > {placeholder} THEN COUNT(*) - {placeholder} ELSE 0 END",
                (minimum, minimum, maximum, maximum),
            )
        if minimum is not None:
            return (
                f"CASE WHEN COUNT(*) < {placeholder} THEN {placeholder} - COUNT(*) ELSE 0 END",
                (minimum, minimum),
            )
        return (
            f"CASE WHEN COUNT(*) > {placeholder} THEN COUNT(*) - {placeholder} ELSE 0 END",
            (maximum, maximum),
        )
    raise RuleEvaluationError(_group_by_refusal(expression))


def _compile_segmented_check(
    rule: RuleConfig,
    rule_index: int,
    table: DiscoveredTable,
    column_name: str | None,
    dialect: Dialect,
    effective_table: str,
    filter_binds: tuple[Any, ...],
    connection_config: ConnectionConfig | None,
) -> _CompiledCheck:
    """Compile a segmented (``group_by``) check into its two bounded statements.

    Split out of :func:`_compile_check` (S3776) so the segmented discipline —
    refuse an expression that cannot segment, refuse ``sample_rows`` with it,
    check the group columns against the table, build the one grouped subquery
    and its two consumers — lives in one place. The check contributes no
    aggregates: :func:`apply_rules` pulls it out of the shared-scan grouping
    and runs it with :func:`_run_segmented_check`.

    Args:
        rule: The rule to compile.
        rule_index: Its position in the rule list.
        table: The target table.
        column_name: The target column, or None for a table-level expression.
        dialect: Resolved dialect.
        effective_table: The FROM (possibly the filtered derived table).
        filter_binds: The row filter's binds, behind the predicate's.
        connection_config: The DSN for capability-probing dialects (REGEX).

    Returns:
        The compiled check, carrying its :class:`_SegmentedPlan`.

    Raises:
        RuleEvaluationError: If the expression cannot segment, ``sample_rows``
            was asked, a group column is unknown, or the parameters are
            invalid.

    Example:
        check = _compile_segmented_check(rule, 0, table, "email", dialect, et, (), cfg)
    """
    expression = rule.expression.strip().upper()
    if expression not in _GROUPABLE_EXPRESSIONS:
        raise RuleEvaluationError(_group_by_refusal(expression))
    if rule.params.get("sample_rows"):
        raise RuleEvaluationError(
            "params.sample_rows is not supported with group_by in v1: a "
            "segmented check's evidence is the failing groups themselves (the "
            f"worst {MAX_GROUP_EVIDENCE}), and a row sample within a group is "
            "not yet defined. Remove sample_rows or group_by."
        )
    group_columns = _checked_group_columns(rule, table)
    quoted_groups = tuple(dialect.quote_identifier(col) for col in group_columns)
    violations_expr, violation_binds = _segmented_violations(
        expression, rule, table, column_name, dialect, connection_config
    )
    alias = dialect.quote_identifier("dqt_grouped")
    grouped = (
        f"SELECT {', '.join(quoted_groups)}, COUNT(*) AS group_rows, "
        f"{violations_expr} AS violations FROM {effective_table} "
        f"GROUP BY {', '.join(quoted_groups)}"
    )
    # The statement text places the grouped subquery's SELECT list (the
    # predicate's binds) ahead of its FROM clause (the filter's binds), so the
    # binds ride in that order — the same discipline the shared aggregates use.
    binds = (*violation_binds, *filter_binds)
    summary_statement = (
        "SELECT COUNT(*) AS total_groups, "
        "COALESCE(SUM(CASE WHEN violations > 0 THEN 1 ELSE 0 END), 0) AS failing_groups, "
        "COALESCE(SUM(violations), 0) AS total_violations, "
        "COALESCE(SUM(group_rows), 0) AS total_rows "
        f"FROM ({grouped}) AS {alias}"
    )
    top_groups_statement = dialect.limited_select_sql(
        f"({grouped}) AS {alias}",
        [*quoted_groups, "group_rows", "violations"],
        where_clause="violations > 0",
        limit=MAX_GROUP_EVIDENCE,
        order_by=[f"{dialect.quote_identifier('violations')} DESC"],
    )
    plan = _SegmentedPlan(
        summary_statement=summary_statement,
        top_groups_statement=top_groups_statement,
        binds=binds,
        group_columns=group_columns,
    )
    return _CompiledCheck(
        rule_index,
        table,
        column_name,
        effective_table,
        (),
        (),
        _segmented_decode_guard,
        segmented=plan,
    )


def _run_segmented_check(
    run_id: str,
    rules: Sequence[RuleConfig],
    cursor: Any,
    check: _CompiledCheck,
) -> list[DQIssue]:
    """Run one segmented check: the summary, then the bounded worst groups.

    Two statements, constant in group cardinality: the summary answers the
    totals in one row, and the bounded fetch names the worst
    ``MAX_GROUP_EVIDENCE`` failing groups. A clean segmentation (zero failing
    groups) returns nothing and never runs the fetch.

    Args:
        run_id: The current run.
        rules: Every rule in the run, indexed by ``rule_index``.
        cursor: Open DBAPI cursor.
        check: The segmented check to run.

    Returns:
        The issues the check produced — empty when every group is clean.

    Example:
        issues = _run_segmented_check("run-1", rules, cursor, check)
    """
    plan = cast(_SegmentedPlan, check.segmented)
    rule = rules[check.rule_index]
    cursor.execute(plan.summary_statement, plan.binds)
    summary = cursor.fetchone()
    total_groups = int(summary[0])
    failing_group_count = int(summary[1])
    total_violations = int(summary[2])
    total_rows = int(summary[3])
    if failing_group_count <= 0:
        return []

    cursor.execute(plan.top_groups_statement, plan.binds)
    failing_groups: list[dict[str, Any]] = []
    width = len(plan.group_columns)
    for row in cursor.fetchall():
        group = {
            col: _json_safe_evidence_value(value)
            for col, value in zip(plan.group_columns, row[:width], strict=True)
        }
        failing_groups.append(
            {
                "group": group,
                "rows": int(row[width]),
                "violations": int(row[width + 1]),
            }
        )
    message = (
        f"{failing_group_count} of {total_groups} group(s) of "
        f"'{check.table.table_name}' by {', '.join(plan.group_columns)} fail "
        f"'{rule.expression}': {total_violations} violation(s) across "
        f"{total_rows} row(s)."
    )
    issue = _issue(
        run_id,
        rule,
        check.table,
        check.column_name,
        message=message,
        evidence={
            "group_by": list(plan.group_columns),
            "total_groups": total_groups,
            "failing_group_count": failing_group_count,
            "total_violations": total_violations,
            "total_rows": total_rows,
            "failing_groups": failing_groups,
            "failing_groups_truncated": failing_group_count > len(failing_groups),
        },
    )
    return _apply_thresholds(
        [issue],
        count=total_violations,
        total_rows=total_rows,
        thresholds=rule.thresholds,
        base_severity=rule.severity,
    )


def _decode_group(
    cursor: Any,
    dialect: Dialect,
    from_clause: str,
    checks: Sequence[_CompiledCheck],
) -> list[list[DQIssue]]:
    """Run one batch of checks and hand each its own slice of the row.

    Args:
        cursor: Open DBAPI cursor.
        dialect: Dialect assembling the statement.
        from_clause: The table reference every check in *checks* reads.
        checks: Checks sharing that table reference.

    Returns:
        The issues each check produced, in the order the checks were given.

    Example:
        per_check = _decode_group(cursor, dialect, '"t"', checks)
    """
    expressions = [expression for check in checks for expression in check.expressions]
    # The statement text places the SELECT list ahead of the FROM clause, so
    # the expression binds come first and the group's single filter bind —
    # one placeholder in the shared derived table, whatever number of checks
    # read through it — comes last. Every check in a group carries the same
    # filter_binds: it is part of the grouping key.
    binds = [bind for check in checks for bind in check.binds]
    binds += list(checks[0].filter_binds)

    values: tuple[Any, ...] = ()
    if expressions:
        values = _run_aggregate(cursor, dialect, from_clause, expressions, binds)

    produced: list[list[DQIssue]] = []
    offset = 0
    for check in checks:
        width = len(check.expressions)
        issues = check.decode(values[offset : offset + width])
        offset += width
        if check.rows_fetch is not None:
            # The rows-fetch verdict replaces the degenerate aggregate one:
            # one bounded statement, its rows in hand. A failure here rides
            # the group's existing containment — retry alone, then an error
            # issue naming the rule — like every other statement this
            # function runs.
            cursor.execute(check.rows_fetch.statement)
            issues = check.rows_fetch.verdict(cursor.fetchall())
        # A non-empty decode output is the check's own "count > 0" signal —
        # every decoder returns [] at zero violations — so the sample read
        # runs exactly when the count says there is something to show.
        if issues and check.sample_statement is not None:
            issues = _attach_sample_rows(cursor, check.sample_statement, check.sample_binds, issues)
        produced.append(issues)
    return produced


def _run_group(
    run_id: str,
    rules: Sequence[RuleConfig],
    cursor: Any,
    dialect: Dialect,
    from_clause: str,
    checks: Sequence[_CompiledCheck],
) -> list[tuple[_CompiledCheck, list[DQIssue], bool]]:
    """Run a batch, falling back to one check at a time if it fails.

    Sharing a query is what makes a table cost one scan; it is also what
    makes a single unusable expression able to fail a statement several
    rules were relying on. When that happens each check is retried alone, so
    the DBA gets every verdict that was computable and an error naming only
    the rule that was not. Without the retry, one typo would blank a whole
    table's report -- a far worse regression than the scans it saved.

    Args:
        run_id: Pipeline run identifier.
        rules: Every rule in the run, indexed by ``rule_index``.
        cursor: Open DBAPI cursor.
        dialect: Dialect assembling the statements.
        from_clause: The table reference every check in *checks* reads.
        checks: Checks sharing that table reference.

    Returns:
        One ``(check, issues, errored)`` triple per check.

    Example:
        outcomes = _run_group(run_id, rules, cursor, dialect, '"t"', checks)
    """
    try:
        return [
            (check, produced, False)
            for check, produced in zip(
                checks, _decode_group(cursor, dialect, from_clause, checks), strict=True
            )
        ]
    except Exception:  # noqa: BLE001
        return [_run_alone(run_id, rules, cursor, dialect, from_clause, check) for check in checks]


def _run_alone(
    run_id: str,
    rules: Sequence[RuleConfig],
    cursor: Any,
    dialect: Dialect,
    from_clause: str,
    check: _CompiledCheck,
) -> tuple[_CompiledCheck, list[DQIssue], bool]:
    """Run one check by itself and report what it produced.

    Args:
        run_id: Pipeline run identifier.
        rules: Every rule in the run, indexed by ``rule_index``.
        cursor: Open DBAPI cursor.
        dialect: Dialect assembling the statement.
        from_clause: The table reference the check reads.
        check: The check to run.

    Returns:
        A ``(check, issues, errored)`` triple.

    Example:
        outcome = _run_alone(run_id, rules, cursor, dialect, '"t"', check)
    """
    try:
        return (check, _decode_group(cursor, dialect, from_clause, [check])[0], False)
    except Exception as error:  # noqa: BLE001
        rule = rules[check.rule_index]
        return (
            check,
            [_evaluation_error_issue(run_id, rule, check.table, check.column_name, error)],
            True,
        )


# ---------------------------------------------------------------------------
# Internal: dialect detection
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _rule_targets(
    rule: RuleConfig, table_level: bool, discovered_tables: list[DiscoveredTable]
) -> Iterator[tuple[DiscoveredTable, str | None]]:
    """Yield every (table, column) target a rule applies to, in order.

    A table-scoped rule has one target per table (``None`` column), whatever
    the column count; a column-scoped rule has one per column. Split out of
    :func:`apply_rules` so the compile loop is one loop, not three nested
    ones (S3776).

    Args:
        rule: The rule to compile.
        table_level: Whether the rule is table-scoped.
        discovered_tables: The run's discovered tables.

    Yields:
        Each (table, column_name) pair the rule applies to.

    Example:
        for table, column in _rule_targets(rule, False, tables):
            ...
    """
    for table in discovered_tables:
        columns: list[str | None] = (
            [None] if table_level else [c.column_name for c in table.columns]
        )
        for column_name in columns:
            yield table, column_name


def _compile_all_checks(
    run_id: str,
    rules: list[RuleConfig],
    discovered_tables: list[DiscoveredTable],
    dialect: Dialect,
    connection_config: ConnectionConfig,
    reference_connections: dict[str, ConnectionConfig] | None = None,
) -> tuple[list[_CompiledCheck], dict[int, list[DQIssue]], list[int], list[int]]:
    """Compile every rule's matching targets into shareable checks.

    Split out of :func:`apply_rules` so the compile phase — compile first,
    connect second, because a misconfigured rule is a configuration mistake
    that costs no database work — lives in one place, and the runner reads as
    compile, run, summarize (S3776).

    Args:
        run_id: Pipeline run identifier.
        rules: The validated rules, in file order.
        discovered_tables: The run's discovered tables.
        dialect: Resolved dialect.
        connection_config: The DSN passed to capability-probing dialects.

    Returns:
        The compiled checks, the per-rule issue lists, the per-rule checked
        counts, and the per-rule compile-error counts.

    Example:
        compiled, by_rule, checked, errored = _compile_all_checks(
            "run-1", rules, tables, dialect, config
        )
    """
    compiled: list[_CompiledCheck] = []
    issues_by_rule: dict[int, list[DQIssue]] = {index: [] for index in range(len(rules))}
    targets_checked = [0] * len(rules)
    targets_error = [0] * len(rules)

    for rule_index, rule in enumerate(rules):
        if not rule.enabled:
            # The summary still names this rule, with zero targets: a disabled
            # rule is a decision the rule file recorded, and the run report
            # showing it did nothing is where that decision stays visible.
            # Silence would repeat NEW-Q.
            continue
        table_level = rule.expression.strip().upper() in TABLE_LEVEL_EXPRESSIONS
        for table, column_name in _rule_targets(rule, table_level, discovered_tables):
            if not _matches_scope(table, column_name, rule):
                continue
            targets_checked[rule_index] += 1
            try:
                compiled.append(
                    _compile_check(
                        run_id,
                        rule,
                        rule_index,
                        table,
                        column_name,
                        dialect,
                        discovered_tables,
                        connection_config,
                        reference_connections,
                    )
                )
            except Exception as error:  # noqa: BLE001
                issues_by_rule[rule_index].append(
                    _evaluation_error_issue(run_id, rule, table, column_name, error)
                )
                targets_error[rule_index] += 1

    return compiled, issues_by_rule, targets_checked, targets_error


def apply_rules(
    run_id: str,
    connection_config: ConnectionConfig | None = None,
    rules: list[RuleConfig] | None = None,
    discovered_tables: list[DiscoveredTable] | None = None,
    reference_connections: dict[str, ConnectionConfig] | None = None,
) -> tuple[list[DQIssue], list[RuleRunResult]]:
    """Evaluate all rules against the discovered tables and return issues and summaries.

    Iterates over *rules*, resolves matching (table, column) combinations via
    scope glob patterns, evaluates each combination with the appropriate SQL
    query, and returns all :class:`~dqt.common.models.DQIssue` objects plus
    a :class:`~dqt.common.models.RuleRunResult` summary per rule.

    When called with no rules or no tables (e.g. from the legacy stub call
    site ``apply_rules(run_id)``), the function returns empty lists
    immediately.

    Args:
        run_id: Unique identifier for the current pipeline run.
        connection_config: Database connection configuration.  Required unless
            *rules* or *discovered_tables* is empty.
        rules: List of validated :class:`~dqt.common.models.RuleConfig`
            objects.  If ``None`` or empty, returns ``([], [])``.
        discovered_tables: Tables returned by
            :func:`~dqt.sql.schema_discovery.discover_schema`.  If ``None``
            or empty, returns ``([], [])``.
        reference_connections: Named secondary connections (parity DQT-09) a
            reconciliation's ``params.reference_connection`` may name. Each is
            opened read-only (enforced at config load) for the reference side
            of a cross-connection reconciliation; ``None`` or empty means no
            rule may name one.

    Returns:
        A ``(issues, summaries)`` tuple where:

        * *issues* is a flat list of all :class:`~dqt.common.models.DQIssue`
          objects produced by failing rules.
        * *summaries* is one :class:`~dqt.common.models.RuleRunResult` per
          rule, even if the rule produced no failures.

    Example::

        issues, summaries = apply_rules(
            run_id="run-001",
            connection_config=conn_cfg,
            rules=rules,
            discovered_tables=tables,
        )
        print(f"{len(issues)} issue(s) from {len(summaries)} rule(s)")
    """
    if not rules or not discovered_tables or connection_config is None:
        return [], []

    dialect = get_dialect_for(connection_config)
    compiled, issues_by_rule, targets_checked, targets_error = _compile_all_checks(
        run_id, rules, discovered_tables, dialect, connection_config, reference_connections
    )

    # Checks reading the same table reference share one scan. That is the
    # whole point: `AGENTS.md` "Performance rules" asks for a table to be read once, not
    # once per rule, and a DBA writes the most rules against the table they
    # care about most. The filter's binds are part of the key beside the
    # from_clause: identical filter text with different values is identical
    # SQL with different populations, and the shared FROM carries one
    # placeholder — which can hold one value.
    # A segmented check (group_by, DQT-08) and a pair-fetch check (a grouped /
    # cross-connection / filtered reconciliation, DQT-09) are not part of a
    # shared scan: each runs its own bounded statements, so both are pulled
    # out before grouping and the shared aggregate query never sees them.
    segmented_checks = [check for check in compiled if check.segmented is not None]
    pair_fetch_checks = [check for check in compiled if check.pair_fetch is not None]
    groups: dict[tuple[str, tuple[Any, ...]], list[_CompiledCheck]] = {}
    for check in compiled:
        if check.segmented is not None or check.pair_fetch is not None:
            continue
        groups.setdefault((check.from_clause, check.filter_binds), []).append(check)

    db_conn = get_connection(connection_config)
    try:
        cursor = db_conn.cursor()
        for (from_clause, _filter_binds), checks in groups.items():
            for check, produced, errored in _run_group(
                run_id, rules, cursor, dialect, from_clause, checks
            ):
                issues_by_rule[check.rule_index].extend(produced)
                targets_error[check.rule_index] += int(errored)
        for check in segmented_checks:
            try:
                produced = _run_segmented_check(run_id, rules, cursor, check)
                errored = False
            except Exception as error:  # noqa: BLE001
                produced = [
                    _evaluation_error_issue(
                        run_id, rules[check.rule_index], check.table, check.column_name, error
                    )
                ]
                errored = True
            issues_by_rule[check.rule_index].extend(produced)
            targets_error[check.rule_index] += int(errored)
        for check in pair_fetch_checks:
            try:
                produced = _run_pair_fetch(run_id, rules, db_conn, check)
                errored = False
            except Exception as error:  # noqa: BLE001
                produced = [
                    _evaluation_error_issue(
                        run_id, rules[check.rule_index], check.table, check.column_name, error
                    )
                ]
                errored = True
            issues_by_rule[check.rule_index].extend(produced)
            targets_error[check.rule_index] += int(errored)
    finally:
        db_conn.close()

    all_issues: list[DQIssue] = []
    summaries: list[RuleRunResult] = []
    for rule_index, rule in enumerate(rules):
        rule_issues = issues_by_rule[rule_index]
        all_issues.extend(rule_issues)
        summaries.append(
            RuleRunResult(
                run_id=run_id,
                rule_name=rule.name,
                targets_checked=targets_checked[rule_index],
                targets_failed=len(rule_issues) - targets_error[rule_index],
                targets_error=targets_error[rule_index],
            )
        )

    return all_issues, summaries
