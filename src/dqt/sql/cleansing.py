"""
dqt.sql.cleansing
=================

Reversible, auditable SQL cleansing for DQT.

Reversibility is a property of the ``cleanse_plan`` / ``cleanse_apply`` /
``revert`` triple, not of every function here. ``apply_cleansing`` is the
legacy one-shot path: it writes a log to memory and returns it, so a caller
who drops the return value has lost the before-values permanently. Prefer the
triple. ``CONVENTIONS-DQT.md`` section 1 S4 draws exactly this line -- a log a
human could replay by hand is an audit trail; automated undo is
reversibility -- and this module used to claim the second while providing
only the first.

All operations in this module are **data-quality cleansing only**:

* **Standardization** — trim whitespace, normalize internal spaces,
  apply case transformations (upper / lower / title).
* **Deduplication** — remove duplicate rows by key columns, retaining
  the first or last occurrence.
* **Lookup-based correction** — replace column values using a mapping
  stored in a domain / knowledge table.
* **Quarantine** (added 2026-12-14, parity Phase 1.7a, extended the same
  day by 1.7b) — *move* the rows a rule marks invalid into a destination
  table the DBA owns, each carrying its reason and plan reference, instead
  of deleting them. The Q3 middle path: deletion leaves the default path,
  the data does not die, and the audit trail stays complete. DQT performs
  no DDL — the destination is created by the DBA from
  :func:`quarantine_ddl` output, and its existence and shape are validated
  at plan time, before anything is written. 1.7a covered the expressions
  whose violating rows are a single portable WHERE clause (NOT NULL,
  RANGE, CONDITIONAL_NOT_NULL); 1.7b added the three that needed an
  extraction shape of their own (UNIQUE — every member of a duplicate
  group moves, because keeping "the first" would be an arbitrary,
  non-reproducible choice about which row survives a destructive
  operation; REFERENCE — the rule fragment's own violation condition, over
  its own join, so the moved set is the counted set by construction;
  REGEX — the dialect's own match predicate). The table-level expressions
  remain out: their verdicts are about a table, not rows.

Design invariants
-----------------

1. Every change is recorded in a :class:`CleansingLog` entry
   (before value, after value, row identifier, column, operation).
2. A plan applied through :func:`cleanse_apply` is **automatically
   reversible**: its log is persisted against the ``plan_id`` and
   :func:`revert` replays it backwards. Changes made through the legacy
   :func:`apply_cleansing` are reversible only by hand, and only while the
   caller still holds the returned log.
3. No schema changes, no DDL, no masking, no compliance features.
4. All SQL is executed through DBAPI2 connections obtained from
   :func:`~dqt.sql._connect.get_connection`, the single connection
   authority (`DQT-08`). Cleansing no longer reaches into the rules
   engine for it: both call the same module, so the read-only guard
   cannot be enforced on one path and skipped on the other.
5. :func:`apply_cleansing` never writes by accident: it raises
   :class:`~dqt.exceptions.ReadOnlyViolationError` if the connection is
   ``read_only`` (the default), and separately defaults to ``dry_run=True``
   so a caller must opt into both a writable connection and an explicit
   commit before any row changes.

Public API
----------

* :class:`CleansingConfig` — declarative config for one cleansing rule.
* :class:`CleansingLog` — single audit entry.
* :class:`CleansingResult` — summary of a full cleansing run.
* :func:`apply_cleansing` — execute a list of configs against a live DB.
* :func:`cleanse` — pipeline adapter called by :class:`~dqt.sql.pipeline.DQTPipeline`.

Example::

    from dqt.common.models import (
    CleansingConfig,
    CleansingLog,
    CleansingPlan,
    CleansingResult,
    ConnectionConfig,
)
    from dqt.sql.cleansing import CleansingConfig, apply_cleansing

    # read_only=False: this connection is being deliberately opted into writes.
    conn_cfg = ConnectionConfig(id="dev", dsn="sqlite:///dev.db", read_only=False)
    configs = [
        CleansingConfig(
            table_name="customers",
            column_name="email",
            operation="standardize",
            params={"case": "lower", "trim": True},
        ),
        CleansingConfig(
            table_name="customers",
            column_name=None,
            operation="deduplicate",
            params={"key_columns": ["email"], "keep": "first"},
        ),
    ]
    # dry_run=False: without it, this call only previews the change and
    # commits nothing.
    result = apply_cleansing(
        run_id="run-001", connection_config=conn_cfg, configs=configs, dry_run=False
    )
    print(f"{result.total_changes} change(s) across {result.tables_affected} table(s)")
"""

from __future__ import annotations

import hashlib
import re
import uuid
import warnings
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

from dqt.common.models import (
    CleansingConfig,
    CleansingLog,
    CleansingPlan,
    CleansingResult,
    ConnectionConfig,
)
from dqt.exceptions import CleansingError, ReadOnlyViolationError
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
from dqt.sql.row_identity import RowIdentity, resolve_row_identity
from dqt.sql.schema_discovery import DiscoveredTable, discover_schema

#: How many rows a cleansing read pulls back at a time.
#:
#: Cleansing is the one facet that genuinely reads rows, because it records a
#: before-value for every change so ``revert()`` can put it back. Reading them
#: all at once puts the planner's memory at the mercy of the table's size, so
#: reads are paged by the row identity instead.
#:
#: Internal and unstable: it is a tuning knob, not part of the promise in
#: ``docs/API-STABILITY.md``.
_READ_PAGE_SIZE = 1000


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _fetch_all_dicts(cursor: Any, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """Execute *sql* and return all rows as plain dicts.

    Args:
        cursor: Open DBAPI cursor.
        sql: SQL query string.
        params: Positional parameters for the query.

    Returns:
        List of row dicts (column name → value).

    Example::

        rows = _fetch_all_dicts(cursor, "SELECT id, email FROM users")
    """
    cursor.execute(sql, params)
    cols = [d[0] for d in cursor.description]
    return [dict(zip(cols, row, strict=True)) for row in cursor.fetchall()]


# ---------------------------------------------------------------------------
# Cleansing operations
# ---------------------------------------------------------------------------


def _identity_from_row_key(row_key: dict[str, Any], dialect: Dialect) -> RowIdentity:
    """Reconstruct how a logged row was addressed, from the log entry itself.

    Storing the identity on every log row would repeat it thousands of times
    for one plan; the key names already carry it.

    Args:
        row_key: The identity recorded when the change was planned.
        dialect: Dialect whose locator name to recognise.

    Returns:
        The :class:`~dqt.sql.row_identity.RowIdentity` that produced *row_key*.

    Raises:
        ValueError: If *row_key* is empty, which would address every row.

    Example:
        identity = _identity_from_row_key({"id": 42}, dialect)
    """
    names = tuple(row_key)
    if not names:
        raise ValueError(
            "A cleansing log entry has no row key. Replaying it would match "
            "every row in the table rather than the one that changed."
        )
    if len(names) == 1 and names[0] == dialect.physical_row_locator:
        return RowIdentity(columns=(), locator=names[0])
    return RowIdentity(columns=names, locator=None)


def _identity_projection(identity: RowIdentity, dialect: Dialect) -> str:
    """Return the SELECT list that reads a row's identity.

    Args:
        identity: How rows of this table are addressed.
        dialect: Dialect used for quoting.

    Returns:
        A comma-separated projection, aliased so the values can be read back
        by name whatever the dialect called them.

    Example:
        projection = _identity_projection(identity, dialect)
    """
    return ", ".join(_identity_projection_list(identity, dialect))


def _identity_projection_list(identity: RowIdentity, dialect: Dialect) -> list[str]:
    """Return the identity projection as separate expressions.

    ``limited_select_sql`` takes a sequence rather than a joined string, so
    the paged reader needs the parts. Joining them is
    :func:`_identity_projection`'s job and is not repeated here.

    Args:
        identity: How rows of this table are addressed.
        dialect: Dialect used for quoting.

    Returns:
        One aliased expression per identity component.

    Example:
        expressions = _identity_projection_list(identity, dialect)
    """
    return [
        f"{expression} AS {dialect.quote_identifier(name)}"
        for expression, name in zip(
            identity.select_expressions(dialect), identity.key_names(), strict=True
        )
    ]


def _iter_pages(
    cursor: Any,
    dialect: Dialect,
    qualified_table: str,
    identity: RowIdentity,
    expressions: list[str],
    where_clause: str | None,
    page_size: int,
) -> Iterator[list[dict[str, Any]]]:
    """Read a table in identity-ordered pages, one bounded query at a time.

    Each page's query completes before the caller sees it, so a caller that
    writes while it reads never has an open result set over the table it is
    modifying. The next page resumes after the last identity seen rather
    than by offset, so a page is neither skipped nor repeated when rows in
    front of the cursor change.

    Args:
        cursor: Open DBAPI cursor. Reused between pages; the caller may
            issue writes on it between them.
        dialect: Dialect supplying the row limit, ordering and placeholders.
        qualified_table: An already-quoted table reference.
        identity: How rows of this table are addressed and ordered.
        expressions: The projection. Must include the identity.
        where_clause: Predicate body without ``WHERE``, or None.
        page_size: Maximum rows per page, which is also the memory bound.

    Yields:
        One non-empty page of rows, each a name-keyed dict.

    Example:
        for page in _iter_pages(cursor, dialect, tbl, identity, cols, None, 1000):
            for row in page:
                ...
    """
    order_by = identity.order_by_expressions(dialect)
    after: dict[str, Any] | None = None

    while True:
        predicate = where_clause
        binds: tuple[Any, ...] = ()
        if after is not None:
            resume = identity.after_clause(dialect)
            predicate = f"({where_clause}) AND ({resume})" if where_clause else resume
            binds = identity.after_bind_values(after)

        cursor.execute(
            dialect.limited_select_sql(
                qualified_table,
                expressions,
                predicate,
                limit=page_size,
                order_by=order_by,
            ),
            binds,
        )
        names = [description[0] for description in cursor.description]
        rows = [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
        if not rows:
            return

        yield rows

        # A short page is the last one. A full page might be, so the loop
        # asks once more and stops on the empty answer -- one extra bounded
        # query in exchange for never truncating a table whose size happens
        # to be a multiple of the page size.
        if len(rows) < page_size:
            return
        after = _read_row_key(rows[-1], identity)


def _read_row_key(row: dict[str, Any], identity: RowIdentity) -> dict[str, Any]:
    """Extract a row's identity from a fetched row.

    Args:
        row: One row as a name-keyed dict.
        identity: How rows of this table are addressed.

    Returns:
        The identity, ready to store in a CleansingLog and replay later.

    Example:
        row_key = _read_row_key(row, identity)
    """
    return {name: row[name] for name in identity.key_names()}


def _apply_standardization(value: str, trim: bool, normalize_spaces: bool, case: str | None) -> str:
    """Apply the standardization operations to one value, in order.

    Split out of :func:`_standardize` so the transformation chain — trim,
    collapse spaces, case — lives in one place and the row loop stays a row
    loop (S3776). The operations apply in the documented order; each is
    independent, and together they are idempotent on the result.

    Args:
        value: The original string value.
        trim: Strip leading and trailing whitespace.
        normalize_spaces: Collapse runs of spaces into one.
        case: ``"upper"``, ``"lower"``, ``"title"``, or None.

    Returns:
        The standardized value.

    Example:
        _apply_standardization("  A  B ", True, False, "lower") == "a b"
    """
    if trim:
        value = value.strip()
    if normalize_spaces:
        value = re.sub(r" +", " ", value)
    if case == "upper":
        value = value.upper()
    elif case == "lower":
        value = value.lower()
    elif case == "title":
        value = value.title()
    return value


def _standardize(
    cursor: Any,
    run_id: str,
    identity: RowIdentity,
    dialect: Dialect,
    schema_name: str | None,
    table_name: str,
    column_name: str,
    params: dict[str, Any],
    dry_run: bool = False,
) -> list[CleansingLog]:
    """Standardize string values in *column_name*.

    Supported params
    ----------------
    trim : bool
        Strip leading and trailing whitespace.  Default ``True``.
    normalize_spaces : bool
        Collapse multiple consecutive spaces into a single space.
        Default ``False``.
    case : str or None
        ``"upper"``, ``"lower"``, or ``"title"``.  ``None`` = no case change.
        Default ``None``.

    Only rows whose value would actually change are logged; when
    *dry_run* is ``False`` they are also updated.  NULL values are skipped.

    Args:
        cursor: Open DBAPI cursor.
        run_id: Pipeline run identifier.
        schema_name: Schema name or ``None``.
        table_name: Target table name.
        column_name: Target column name.
        params: Standardization parameters (see above).
        dry_run: When ``True``, compute and log the rows that would change
            without executing the ``UPDATE`` statement.

    Returns:
        List of :class:`CleansingLog` entries, one per (would-be) changed row.

    Example::

        logs = _standardize(cursor, "run-1", None, "users", "email",
                            {"case": "lower", "trim": True}, dry_run=False)
    """
    trim = params.get("trim", True)
    normalize_spaces = params.get("normalize_spaces", False)
    case = params.get("case")  # "upper" | "lower" | "title" | None
    # Quoting comes from the *live* dialect, never from a name-only fallback:
    # a fallback defaults to SQLite, and on another engine that silently
    # changes what the statement means (brackets vs. double quotes, and a
    # schema qualifier that must not be dropped).
    tbl = dialect.qualified_identifier(schema_name, table_name)
    col = dialect.quote_identifier(column_name)
    placeholder = dialect.parameter_placeholder

    logs: list[CleansingLog] = []
    pages = _iter_pages(
        cursor,
        dialect,
        tbl,
        identity,
        [*_identity_projection_list(identity, dialect), col],
        f"{col} IS NOT NULL",
        _READ_PAGE_SIZE,
    )
    for page in pages:
        for row in page:
            original: str = str(row[column_name])
            value = _apply_standardization(original, trim, normalize_spaces, case)

            if value != original:
                if not dry_run:
                    row_key = _read_row_key(row, identity)
                    cursor.execute(
                        f"UPDATE {tbl} SET {col} = {placeholder} "
                        f"WHERE {identity.where_clause(dialect)}",
                        (value, *identity.bind_values(row_key)),
                    )
                logs.append(
                    CleansingLog(
                        run_id=run_id,
                        operation="standardize",
                        schema_name=schema_name,
                        table_name=table_name,
                        column_name=column_name,
                        row_key=_read_row_key(row, identity),
                        before_value=original,
                        after_value=value,
                    )
                )
    return logs


def _deduplicate(
    cursor: Any,
    run_id: str,
    identity: RowIdentity,
    dialect: Dialect,
    schema_name: str | None,
    table_name: str,
    params: dict[str, Any],
    dry_run: bool = False,
) -> list[CleansingLog]:
    """Remove duplicate rows based on key columns.

    Supported params
    ----------------
    key_columns : list[str]
        Column(s) that define a duplicate.  **Required.**
    keep : str
        ``"first"`` (keep the earliest row by identity order) or ``"last"``
        (keep the latest).
        Default ``"first"``.

    For every set of duplicates, all rows except the one to keep are
    (would be, when *dry_run* is ``True``) deleted, and a
    :class:`CleansingLog` entry is written for each such row.

    Args:
        cursor: Open DBAPI cursor.
        run_id: Pipeline run identifier.
        schema_name: Schema name or ``None``.
        table_name: Target table name.
        params: Deduplication parameters (see above).
        dry_run: When ``True``, identify the rows that would be deleted
            without executing the ``DELETE`` statement.

    Returns:
        List of :class:`CleansingLog` entries, one per (would-be) deleted row.

    Raises:
        ValueError: If *key_columns* is missing or empty.

    Example::

        logs = _deduplicate(cursor, "run-1", None, "users",
                            {"key_columns": ["email"], "keep": "first"}, dry_run=False)
    """
    key_columns: list[str] = params.get("key_columns", [])
    if not key_columns:
        raise ValueError("deduplicate operation requires params.key_columns (non-empty list).")
    keep: str = params.get("keep", "first")
    tbl = dialect.qualified_identifier(schema_name, table_name)

    quoted_keys = [dialect.quote_identifier(c) for c in key_columns]
    key_expr = ", ".join(quoted_keys)
    # A NULL-valued key column is not equal to another NULL for duplicate purposes —
    # GROUP BY would otherwise collapse all NULL-keyed rows into one "duplicate" group
    # and delete genuinely distinct rows. Exclude any row with a NULL key column.
    not_null_guard = " AND ".join(f"{qk} IS NOT NULL" for qk in quoted_keys)

    # Rank each row within its duplicate group and delete everything after the
    # first. This used to be `rowid NOT IN (SELECT MIN(rowid) ... GROUP BY ...)`,
    # which is SQLite-only twice over: rowid does not exist elsewhere, and
    # PostgreSQL has no aggregate over its ctid equivalent either. A window
    # function is portable across SQLite 3.25+, PostgreSQL and SQL Server, and
    # it handles a composite key without needing an aggregate at all (NEW-M).
    order_expr = ", ".join(identity.select_expressions(dialect))
    direction = "ASC" if keep == "first" else "DESC"
    # Every column comes back with the ranking, not one SELECT * per duplicate
    # afterwards. A DELETE has no after-value, so revert() needs the whole row,
    # and the ranked query already visits exactly those rows -- asking again,
    # once per row, was per-row work over a table.
    #
    # The identity is projected separately only where it is not already among
    # the columns: a primary key is, a physical locator is not.
    #
    # A bare `*`, not `{tbl}.*`: the FROM clause holds exactly one table, so
    # the star is already unambiguous, and a schema-qualified prefix would be
    # a three-part column reference (`"public"."orders".*`) which PostgreSQL
    # rejects. SQLite happened to hide this by suppressing its own `main`
    # schema, which is exactly the kind of coverage hole a fallback quoting
    # path creates.
    ranked_projection = "*"
    if identity.locator is not None:
        ranked_projection = f"{_identity_projection(identity, dialect)}, {ranked_projection}"
    ranked_sql = f"""
        SELECT
            {ranked_projection},
            ROW_NUMBER() OVER (
                PARTITION BY {key_expr}
                ORDER BY {order_expr} {direction}
            ) AS dqt_rank
        FROM {tbl}
        WHERE {not_null_guard}
    """
    # The doomed rows are streamed, never materialised: a table with two
    # million duplicates must not pay two million row-dicts to be deduped,
    # and the delete itself is one set-based statement the engine walks
    # (delete_duplicates_sql) rather than a walk of round-trips. The ranking
    # orders by the row identity, which is unique per row, so the rank is a
    # total order and the streamed log agrees exactly with the deleted set.
    identity_columns = identity.select_expressions(dialect)
    logs: list[CleansingLog] = []
    stream = dialect.streaming_cursor(cursor.connection)
    try:
        stream.execute(f"SELECT * FROM ({ranked_sql}) AS dqt_ranked WHERE dqt_rank > 1")
        names = [description[0] for description in stream.description]
        while True:
            page = stream.fetchmany(_READ_PAGE_SIZE)
            if not page:
                break
            for row in page:
                keyed = dict(zip(names, row, strict=True))
                row_key = _read_row_key(keyed, identity)
                before = {name: value for name, value in keyed.items() if name != "dqt_rank"}
                logs.append(
                    CleansingLog(
                        run_id=run_id,
                        operation="deduplicate",
                        schema_name=schema_name,
                        table_name=table_name,
                        column_name=None,
                        row_key=row_key,
                        before_value=before,
                        after_value=None,
                    )
                )
    finally:
        stream.close()
    if not dry_run:
        cursor.execute(dialect.delete_duplicates_sql(tbl, ranked_sql, identity_columns))
    return logs


def _lookup_correct(
    cursor: Any,
    run_id: str,
    identity: RowIdentity,
    dialect: Dialect,
    schema_name: str | None,
    table_name: str,
    column_name: str,
    params: dict[str, Any],
    dry_run: bool = False,
) -> list[CleansingLog]:
    """Replace column values using a domain lookup table.

    The lookup table must have exactly two relevant columns:
    a ``from_column`` (raw / incorrect value) and a ``to_column``
    (correct / canonical value).  Any row in *table_name* whose
    *column_name* value matches a ``from_column`` entry is updated to
    the corresponding ``to_column`` value.

    Supported params
    ----------------
    lookup_table : str
        Name of the lookup / domain table.  **Required.**
    from_column : str
        Column in the lookup table containing raw values.  Default ``"from_value"``.
    to_column : str
        Column in the lookup table containing canonical values.  Default ``"to_value"``.
    lookup_schema : str or None
        Schema of the lookup table.  Defaults to the same schema as *table_name*.

    Args:
        cursor: Open DBAPI cursor.
        run_id: Pipeline run identifier.
        schema_name: Schema name of the target table, or ``None``.
        table_name: Target table name.
        column_name: Target column name.
        params: Lookup correction parameters (see above).
        dry_run: When ``True``, identify the rows that would be corrected
            without executing the ``UPDATE`` statement.

    Returns:
        List of :class:`CleansingLog` entries, one per (would-be) corrected row.

    Raises:
        ValueError: If *lookup_table* param is missing.

    Example::

        logs = _lookup_correct(
            cursor, "run-1", None, "orders", "status",
            {"lookup_table": "status_map",
             "from_column": "raw_status",
             "to_column": "canonical_status"},
            dry_run=False,
        )
    """
    lookup_table: str = params.get("lookup_table", "")
    if not lookup_table:
        raise ValueError("lookup_correct operation requires params.lookup_table.")
    from_col: str = params.get("from_column", "from_value")
    to_col: str = params.get("to_column", "to_value")
    lookup_schema: str | None = params.get("lookup_schema", schema_name)

    tbl = dialect.qualified_identifier(schema_name, table_name)
    lookup_tbl = dialect.qualified_identifier(lookup_schema, lookup_table)
    col = dialect.quote_identifier(column_name)
    placeholder = dialect.parameter_placeholder
    from_col_q = dialect.quote_identifier(from_col)
    to_col_q = dialect.quote_identifier(to_col)

    # The mapping is read whole and deliberately: it is a dictionary the
    # operation looks every row up in, so paging it would only move the
    # same rows into memory more slowly. It is bounded by the number of
    # corrections a DBA has written down, not by the table being cleansed.
    mapping_rows = _fetch_all_dicts(
        cursor,
        f"SELECT {from_col_q}, {to_col_q} FROM {lookup_tbl}",
    )
    mapping: dict[Any, Any] = {r[from_col]: r[to_col] for r in mapping_rows}
    if not mapping:
        return []

    logs: list[CleansingLog] = []
    pages = _iter_pages(
        cursor,
        dialect,
        tbl,
        identity,
        [*_identity_projection_list(identity, dialect), col],
        f"{col} IS NOT NULL",
        _READ_PAGE_SIZE,
    )
    for page in pages:
        for row in page:
            old_val = row[column_name]
            if old_val not in mapping:
                continue
            new_val = mapping[old_val]
            if not dry_run:
                cursor.execute(
                    f"UPDATE {tbl} SET {col} = {placeholder} "
                    f"WHERE {identity.where_clause(dialect)}",
                    (new_val, *identity.bind_values(_read_row_key(row, identity))),
                )
            logs.append(
                CleansingLog(
                    run_id=run_id,
                    operation="lookup_correct",
                    schema_name=schema_name,
                    table_name=table_name,
                    column_name=column_name,
                    row_key=_read_row_key(row, identity),
                    before_value=old_val,
                    after_value=new_val,
                )
            )
    return logs


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Quarantine (Phase 1.7a): move invalid rows instead of deleting them
# ---------------------------------------------------------------------------

#: The columns a quarantine destination carries besides the source's: why the
#: row moved, when, and under which reference. Fixed names — the generated
#: DDL and DQT's validation agree on them by definition.
QUARANTINE_REASON_COLUMN = "dqt_quarantine_reason"
QUARANTINE_AT_COLUMN = "dqt_quarantined_at"
QUARANTINE_PLAN_COLUMN = "dqt_plan_id"

#: The expressions quarantine can move rows for: the ones whose violating
#: rows the engine can name. 1.7a's three are a single portable WHERE
#: clause; 1.7b's three carry an extraction shape of their own — UNIQUE's
#: is a duplicate-group membership test (every member of a group moves),
#: REFERENCE's is the rule fragment's own violation condition (moved set =
#: counted set, by construction), REGEX's is the dialect's match predicate.
#: Parity DQT-03's STRING_LENGTH and WHITESPACE join the portable group,
#: built by the rule engine's own hygiene predicates — the moved set is
#: the counted set by construction, same as REFERENCE. The table-level
#: expressions stay out: their verdicts are about a table, not rows.
#: Parity DQT-05's COLUMN_ORDER joins the same group, through the
#: engine's shared operator/predicate module.
_QUARANTINE_EXPRESSIONS = (
    "NOT NULL",
    "RANGE",
    "CONDITIONAL_NOT_NULL",
    "UNIQUE",
    "REFERENCE",
    "REGEX",
    "STRING_LENGTH",
    "WHITESPACE",
    "COLUMN_ORDER",
)


def _quarantine_destination(table_name: str, params: dict[str, Any]) -> str:
    """The destination table a quarantine config names, or its default.

    Args:
        table_name: The source table's name.
        params: The operation's parameters.

    Returns:
        The destination table name — ``params.quarantine_table`` when given,
        else ``<table>_quarantined``.

    Raises:
        ValueError: If ``params.quarantine_table`` is present and not a
            non-empty string.

    Example:
        assert _quarantine_destination("orders", {}) == "orders_quarantined"
    """
    raw = params.get("quarantine_table")
    if raw is None:
        return f"{table_name}_quarantined"
    if not isinstance(raw, str) or not raw:
        raise ValueError(
            "quarantine params.quarantine_table must be a non-empty string when given."
        )
    return raw


def quarantine_ddl(dialect: Dialect, source: DiscoveredTable, destination_name: str) -> str:
    """Generate the DDL for a quarantine destination.

    DQT performs no DDL — design invariant 3 — so the destination is the
    DBA's to create, and this is the paste they need: the dialect's
    type-exact copy of the source (``SELECT INTO`` / ``CREATE TABLE AS
    SELECT ... WHERE 1=0`` — the engine copies lengths and precision, which
    a hand-written CREATE from a catalogue type name could not), followed
    by one ALTER per evidence column (reason, ISO-8601 timestamp, plan
    reference). Plan-time validation checks a created table against the
    shape this produces, and the error for a missing destination carries
    these statements, so the fix is one paste away.

    Args:
        dialect: Dialect supplying quoting and the copy/ALTER syntax.
        source: The discovered table whose rows would be quarantined.
        destination_name: The destination table's name.

    Returns:
        The statements, in order, joined for a SQL tool's batch.

    Example:
        ddl = quarantine_ddl(SqliteDialect(), table, "orders_quarantined")
        assert "CREATE TABLE" in ddl
    """
    source_ref = dialect.qualified_identifier(source.schema_name, source.table_name)
    dest_ref = dialect.qualified_identifier(source.schema_name, destination_name)
    statements = dialect.quarantine_table_ddl(
        source_ref,
        dest_ref,
        (QUARANTINE_REASON_COLUMN, QUARANTINE_AT_COLUMN, QUARANTINE_PLAN_COLUMN),
    )
    return ";\n".join(statements) + ";"


def _checked_column(
    rule: dict[str, Any], key: str, known_columns: set[str], table_name: str
) -> str:
    """Read one column from a quarantine rule and check it exists on the table.

    A typo'd column is a configuration mistake named as one here, before any
    SQL is built, rather than a driver error discovered mid-move (S3776
    support for the per-expression quarantine compilers).

    Args:
        rule: The rule sub-config.
        key: The param key holding the column name (``column`` or
            ``when_column``).
        known_columns: The source table's column names.
        table_name: The source table's name, for the error message.

    Returns:
        The column name.

    Raises:
        ValueError: If the key is missing/empty or names a column the table
            does not have.

    Example:
        _checked_column(rule, "column", {"email"}, "orders")
    """
    raw = rule.get(key)
    if not isinstance(raw, str) or not raw:
        raise ValueError(f"quarantine rule requires params.rule.{key}.")
    if raw not in known_columns:
        raise ValueError(
            f"quarantine rule column {raw!r} is not a column of {table_name!r}. "
            f"Known columns: {sorted(known_columns)}."
        )
    return raw


def _quarantine_not_null(
    rule: dict[str, Any], dialect: Dialect, known_columns: set[str], table_name: str
) -> tuple[str, str, tuple[Any, ...]]:
    """The predicate for a NOT NULL quarantine: the column IS NULL, or one of
    the rule's coded sentinels (parity DQT-02), with no join.

    Split out of :func:`_quarantine_predicate` so each expression's shape
    lives in one place (S3776). The predicate is the rule engine's own
    shared one, so the moved set is the counted set by construction.

    Args:
        rule: The rule sub-config.
        dialect: Dialect supplying quoting.
        known_columns: The source table's column names.
        table_name: The source table's name, for error messages.

    Returns:
        Empty FROM suffix, the missing-value predicate, and the sentinel
        binds (none without sentinels).

    Example:
        suffix, where, binds = _quarantine_not_null(rule, dialect, cols, "orders")
    """
    column = dialect.quote_identifier(_checked_column(rule, "column", known_columns, table_name))
    sentinels = checked_sentinels(rule["sentinels"]) if "sentinels" in rule else ()
    predicate, binds = coded_missing_predicate(column, sentinels, dialect)
    return "", predicate, binds


def _quarantine_range_predicate(
    rule: dict[str, Any], dialect: Dialect, known_columns: set[str], table_name: str
) -> tuple[str, str, tuple[Any, ...]]:
    """The predicate for a RANGE quarantine: outside [min, max], NULL excluded.

    Split out of :func:`_quarantine_predicate` (S3776). The bounds are bound
    parameters; a NULL never moves (the rule's own count never saw it).

    Args:
        rule: The rule sub-config (``min``/``max``).
        dialect: Dialect supplying quoting and the placeholder.
        known_columns: The source table's column names.
        table_name: The source table's name, for error messages.

    Returns:
        Empty FROM suffix, the out-of-range predicate, the bound values.

    Raises:
        ValueError: If a bound is not a number, or neither bound is given.

    Example:
        suffix, where, binds = _quarantine_range_predicate(rule, dialect, cols, "orders")
    """
    quoted = dialect.quote_identifier(_checked_column(rule, "column", known_columns, table_name))
    minimum = rule.get("min")
    maximum = rule.get("max")
    for name, value in (("min", minimum), ("max", maximum)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int | float)):
            raise ValueError(f"quarantine RANGE {name} must be a number, got {value!r}.")
    if minimum is None and maximum is None:
        raise ValueError("quarantine RANGE requires at least one of min / max.")
    conditions: list[str] = []
    binds: list[Any] = []
    if minimum is not None:
        conditions.append(f"{quoted} < {dialect.parameter_placeholder}")
        binds.append(minimum)
    if maximum is not None:
        conditions.append(f"{quoted} > {dialect.parameter_placeholder}")
        binds.append(maximum)
    return (
        "",
        f"{quoted} IS NOT NULL AND ({' OR '.join(conditions)})",
        tuple(binds),
    )


def _quarantine_string_length(
    rule: dict[str, Any], dialect: Dialect, known_columns: set[str], table_name: str
) -> tuple[str, str, tuple[Any, ...]]:
    """The predicate for a STRING_LENGTH quarantine: outside [min, max], NULL excluded.

    Built by the rule engine's own shared predicate, so the moved set is
    the counted set *by construction* -- the REFERENCE lesson, applied to
    a rule whose predicate is simple enough to share outright.

    Args:
        rule: The rule sub-config (``min``/``max``).
        dialect: Dialect supplying quoting, the length expression and the
            placeholder.
        known_columns: The source table's column names.
        table_name: The source table's name, for error messages.

    Returns:
        Empty FROM suffix, the outside-bounds predicate, the bound values.

    Raises:
        ValueError: If the bounds do not describe a runnable check.

    Example:
        suffix, where, binds = _quarantine_string_length(rule, dialect, cols, "orders")
    """
    quoted = dialect.quote_identifier(_checked_column(rule, "column", known_columns, table_name))
    min_val, max_val = checked_length_bounds(rule)
    predicate, binds = string_length_condition(quoted, dialect, min_val, max_val)
    return "", predicate, binds


def _quarantine_whitespace(
    rule: dict[str, Any], dialect: Dialect, known_columns: set[str], table_name: str
) -> tuple[str, str, tuple[Any, ...]]:
    """The predicate for a WHITESPACE quarantine: the failing mode, NULL excluded.

    Built by the rule engine's own shared predicate -- the same
    construction lesson as STRING_LENGTH.

    Args:
        rule: The rule sub-config (``mode``).
        dialect: Dialect supplying quoting and the placeholder.
        known_columns: The source table's column names.
        table_name: The source table's name, for error messages.

    Returns:
        Empty FROM suffix, the failing-mode predicate, the bound values.

    Raises:
        ValueError: If the mode is not in the closed set.

    Example:
        suffix, where, binds = _quarantine_whitespace(rule, dialect, cols, "orders")
    """
    quoted = dialect.quote_identifier(_checked_column(rule, "column", known_columns, table_name))
    predicate, binds = whitespace_condition(quoted, dialect, rule.get("mode"))
    return "", predicate, binds


def _quarantine_conditional_not_null(
    rule: dict[str, Any], dialect: Dialect, known_columns: set[str], table_name: str
) -> tuple[str, str, tuple[Any, ...]]:
    """The predicate for a CONDITIONAL_NOT_NULL quarantine: then IS NULL when = X.

    Split out of :func:`_quarantine_predicate` (S3776). The key-presence check
    mirrors the rule engine's.

    Args:
        rule: The rule sub-config (``column``, ``when_column``, ``when_equals``).
        dialect: Dialect supplying quoting and the placeholder.
        known_columns: The source table's column names.
        table_name: The source table's name, for error messages.

    Returns:
        Empty FROM suffix, the conditional predicate, the bound value.

    Raises:
        ValueError: If ``when_equals`` is absent.

    Example:
        suffix, where, binds = _quarantine_conditional_not_null(rule, dialect, cols, "orders")
    """
    column = _checked_column(rule, "column", known_columns, table_name)
    when_column = _checked_column(rule, "when_column", known_columns, table_name)
    if "when_equals" not in rule:
        raise ValueError("quarantine CONDITIONAL_NOT_NULL requires params.rule.when_equals.")
    quoted_column = dialect.quote_identifier(column)
    quoted_when = dialect.quote_identifier(when_column)
    return (
        "",
        f"{quoted_when} = {dialect.parameter_placeholder} AND {quoted_column} IS NULL",
        (rule["when_equals"],),
    )


def _quarantine_column_order(
    rule: dict[str, Any], dialect: Dialect, known_columns: set[str], table_name: str
) -> tuple[str, str, tuple[Any, ...]]:
    """The predicate for a COLUMN_ORDER quarantine: the engine's own condition.

    Built by the rule engine's shared predicate and operator map, so the
    moved set is the counted set *by construction* -- the REFERENCE lesson,
    followed by STRING_LENGTH/WHITESPACE and here too.

    Args:
        rule: The rule sub-config (``left_column``, ``op``, ``right_column``).
        dialect: Dialect supplying quoting.
        known_columns: The source table's column names.
        table_name: The source table's name, for error messages.

    Returns:
        Empty FROM suffix, the violation predicate, no binds.

    Raises:
        ValueError: If a column is unknown, the two sides are the same
            column, or the operator is outside the closed map.

    Example:
        suffix, where, binds = _quarantine_column_order(rule, dialect, cols, "bookings")
    """
    left = _checked_column(rule, "left_column", known_columns, table_name)
    right = _checked_column(rule, "right_column", known_columns, table_name)
    if left == right:
        raise ValueError(
            f"quarantine COLUMN_ORDER left_column and right_column must differ (both are '{left}')."
        )
    sql_op = checked_operator(rule.get("op"))
    quoted_left = dialect.quote_identifier(left)
    quoted_right = dialect.quote_identifier(right)
    return "", column_order_condition(quoted_left, quoted_right, sql_op), ()


def _quarantine_unique(
    rule: dict[str, Any],
    source: DiscoveredTable,
    table_name: str,
    dialect: Dialect,
    known_columns: set[str],
) -> tuple[str, str, tuple[Any, ...]]:
    """The predicate for a UNIQUE quarantine: every member of a duplicate group.

    Split out of :func:`_quarantine_predicate` (S3776). Keeping "the first"
    member would be an arbitrary choice about which row survives a destructive
    operation; the moved set is what the DBA can reason about. NULLs never move.

    Args:
        rule: The rule sub-config.
        source: The discovered source table.
        table_name: The source table's name.
        dialect: Dialect supplying quoting.
        known_columns: The source table's column names.

    Returns:
        Empty FROM suffix, the duplicate-group membership predicate, no binds.

    Example:
        suffix, where, binds = _quarantine_unique(rule, source, "orders", dialect, cols)
    """
    column = dialect.quote_identifier(_checked_column(rule, "column", known_columns, table_name))
    qualified = dialect.qualified_identifier(source.schema_name, table_name)
    return (
        "",
        f"{column} IN (SELECT {column} FROM {qualified} "
        f"GROUP BY {column} HAVING COUNT(*) > 1) AND {column} IS NOT NULL",
        (),
    )


def _quarantine_reference(
    rule: dict[str, Any],
    source: DiscoveredTable,
    table_name: str,
    dialect: Dialect,
    known_columns: set[str],
) -> tuple[str, str, tuple[Any, ...]]:
    """The predicate for a REFERENCE quarantine: the rule fragment's own condition.

    Split out of :func:`_quarantine_predicate` (S3776). Built by the same
    function the rule engine counts with, so the moved set is the counted set
    *by construction*, not by a second reading that could drift.

    Args:
        rule: The rule sub-config (the reference set + ``normalize_persian``).
        source: The discovered source table.
        table_name: The source table's name.
        dialect: Dialect supplying the fragment builder.
        known_columns: The source table's column names.

    Returns:
        The fragment's join clause, violation condition, and binds.

    Example:
        suffix, where, binds = _quarantine_reference(rule, source, "orders", dialect, cols)
    """
    reference = reference_set_from_params(rule)
    normalized = bool(rule.get("normalize_persian", False))
    fragment = unmatched_count_fragment(
        dialect,
        source.schema_name,
        table_name,
        _checked_column(rule, "column", known_columns, table_name),
        reference,
        normalize_persian=normalized,
    )
    return (
        fragment.join_clause or "",
        fragment.violation_condition,
        fragment.binds,
    )


def _quarantine_regex(
    rule: dict[str, Any], dialect: Dialect, known_columns: set[str], table_name: str
) -> tuple[str, str, tuple[Any, ...]]:
    """The predicate for a REGEX quarantine: the dialect's own match predicate.

    Split out of :func:`_quarantine_predicate` (S3776). A dialect with no
    regex support raises here, at plan time, exactly as the rule engine refuses.

    Args:
        rule: The rule sub-config (``pattern``).
        dialect: Dialect supplying the match predicate.
        known_columns: The source table's column names.
        table_name: The source table's name, for error messages.

    Returns:
        Empty FROM suffix, the not-matching predicate, the bound pattern.

    Raises:
        ValueError: If ``pattern`` is missing or empty.

    Example:
        suffix, where, binds = _quarantine_regex(rule, dialect, cols, "orders")
    """
    pattern = rule.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("quarantine REGEX requires params.rule.pattern.")
    column = dialect.quote_identifier(_checked_column(rule, "column", known_columns, table_name))
    return "", dialect.regex_not_matching_predicate(column, pattern), (pattern,)


def _quarantine_predicate(
    rule: dict[str, Any],
    source: DiscoveredTable,
    table_name: str,
    dialect: Dialect,
) -> tuple[str, str, tuple[Any, ...]]:
    """The FROM-suffix, WHERE clause and binds selecting a rule's violating rows.

    1.7a's three expressions violate through a single portable WHERE clause
    and carry no FROM suffix, as do parity DQT-03's STRING_LENGTH and
    WHITESPACE and DQT-05's COLUMN_ORDER — through the rule engine's own
    shared predicates, so the moved set is the counted set by construction.
    1.7b's three carry an extraction shape of their own:

    * **UNIQUE** — every member of a duplicate group moves, not just the
      count's "extra" rows: keeping "the first" member would be an
      arbitrary, non-reproducible choice about which row survives a
      destructive operation, and the moved set is what the DBA can reason
      about ("all rows whose email appears twice"). NULLs never move — the
      rule engine's ``COUNT(col)`` never saw them either.
    * **REFERENCE** — the rule fragment's own ``violation_condition``, over
      the fragment's own join, built by the same function the rule engine
      counts with: the moved set is the counted set *by construction*, not
      by a second reading that could drift. A NULL in the reference side
      cannot make the predicate UNKNOWN — the join form exists to avoid
      exactly that.
    * **REGEX** — the dialect's own match predicate: the same pure function
      the rule engine's aggregate wraps, asked with the same inputs. On a
      dialect with no regex support this raises here, at plan time, by
      name — the rule engine refuses the same way.

    Columns are checked against the discovered table before any SQL is
    built: a typo'd column is a configuration mistake named as one, not a
    driver error discovered mid-move.

    Args:
        rule: The rule sub-config (expression plus its parameters).
        source: The discovered source table.
        table_name: The source table's name, for error messages.
        dialect: Dialect supplying quoting and the placeholder.

    Returns:
        The FROM suffix (a join, or empty), the predicate body (without
        ``WHERE``), and the bind values in placeholder order. The suffix
        comes before the predicate because the statement text places the
        FROM clause ahead of the WHERE — the lesson the bind-order fix
        taught the rule engine.

    Raises:
        ValueError: On a table-level expression, a missing or unknown
            column, RANGE bounds that are not numbers, or a REFERENCE/REGEX
            parameter that does not describe a check.

    Example:
        suffix, where, binds = _quarantine_predicate(
            {"expression": "NOT NULL", "column": "email"}, table, "orders", dialect
        )
    """
    expression = str(rule.get("expression", "")).strip().upper()
    if expression not in _QUARANTINE_EXPRESSIONS:
        raise ValueError(
            f"quarantine does not move rows for {expression!r}: "
            f"supported — {', '.join(_QUARANTINE_EXPRESSIONS)}. The table-level "
            "expressions' verdicts are about a table, not rows, so there is "
            "no failing-row set to move."
        )

    known_columns = {c.column_name for c in source.columns}

    if expression == "NOT NULL":
        return _quarantine_not_null(rule, dialect, known_columns, table_name)
    if expression == "RANGE":
        return _quarantine_range_predicate(rule, dialect, known_columns, table_name)
    if expression == "CONDITIONAL_NOT_NULL":
        return _quarantine_conditional_not_null(rule, dialect, known_columns, table_name)
    if expression == "UNIQUE":
        return _quarantine_unique(rule, source, table_name, dialect, known_columns)
    if expression == "REFERENCE":
        return _quarantine_reference(rule, source, table_name, dialect, known_columns)
    if expression == "STRING_LENGTH":
        return _quarantine_string_length(rule, dialect, known_columns, table_name)
    if expression == "WHITESPACE":
        return _quarantine_whitespace(rule, dialect, known_columns, table_name)
    if expression == "COLUMN_ORDER":
        return _quarantine_column_order(rule, dialect, known_columns, table_name)
    return _quarantine_regex(rule, dialect, known_columns, table_name)


def _move_row_to_quarantine(
    cursor: Any,
    dialect: Dialect,
    source_table: str,
    identity: RowIdentity,
    row: dict[str, Any],
    destination_ref: str,
    *,
    reason: str,
    plan_reference: str,
    moment: datetime,
) -> None:
    """Move one row: INSERT it (plus evidence) into the destination, DELETE
    it from the source.

    The two statements run inside the caller's transaction — the move is
    atomic or it did not happen. The timestamp is the moment of the move,
    not of the plan: a plan can wait days before it is applied, and the
    quarantine table should say when the row actually moved.

    Args:
        cursor: Open DBAPI cursor, inside the caller's transaction.
        dialect: Dialect supplying quoting and the placeholder.
        source_table: The already-qualified source table.
        identity: How the row is addressed (a primary key — quarantine
            refuses locator identities at plan time).
        row: The full row, as read at plan time (or as the plan recorded it).
        destination_ref: The already-qualified destination table.
        reason: The evidence text recorded with the row.
        plan_reference: The plan id, or the run id on the legacy path.
        moment: The timestamp written to the evidence column.

    Example:
        _move_row_to_quarantine(
            cursor, dialect, '"orders"', identity, row, '"orders_quarantined"',
            reason="email must be present", plan_reference="plan-x",
            moment=datetime.now(UTC),
        )
    """
    excluded = set(identity.key_names()) if identity.locator is not None else set()
    columns = [name for name in row if name not in excluded]
    evidence = (QUARANTINE_REASON_COLUMN, QUARANTINE_AT_COLUMN, QUARANTINE_PLAN_COLUMN)
    all_columns = columns + list(evidence)
    placeholders = ", ".join([dialect.parameter_placeholder] * len(all_columns))
    quoted = ", ".join(dialect.quote_identifier(name) for name in all_columns)
    cursor.execute(
        f"INSERT INTO {destination_ref} ({quoted}) VALUES ({placeholders})",
        tuple(row[name] for name in columns) + (reason, moment.isoformat(sep=" "), plan_reference),
    )
    row_key = {name: row[name] for name in identity.key_names()}
    cursor.execute(
        f"DELETE FROM {source_table} WHERE {identity.where_clause(dialect)}",
        identity.bind_values(row_key),
    )


def _quarantine(
    cursor: Any,
    run_id: str,
    identity: RowIdentity,
    dialect: Dialect,
    schema_name: str | None,
    table_name: str,
    params: dict[str, Any],
    dry_run: bool,
    tables: dict[str, list[DiscoveredTable]],
) -> list[CleansingLog]:
    """Identify — and, when not dry, move — the rows a rule marks invalid.

    This is the Q3 middle path: a row that fails a rule is *moved* to a
    quarantine table the DBA owns, with its reason, instead of being deleted
    by a tool. DQT performs no DDL (invariant 3): the destination is created
    by the DBA from :func:`quarantine_ddl` output, and its existence and
    shape are validated here — at plan time, before anything is written, so
    a missing or incompatible destination fails with the exact CREATE
    statement in the error.

    Args:
        cursor: Open DBAPI cursor.
        run_id: Pipeline run identifier (the legacy path's plan reference).
        identity: How the source table's rows are addressed.
        dialect: Resolved dialect.
        schema_name: The config's schema qualifier, or None.
        table_name: The source table.
        params: The operation's parameters (rule, reason, quarantine_table).
        dry_run: When True, identify the rows without moving them.
        tables: The run's discovered tables, keyed by name — the one
            discovery this plan pays for.

    Returns:
        One :class:`CleansingLog` per violating row: the whole row as
        ``before_value``, the evidence (destination, reason) as
        ``after_value``.

    Raises:
        ValueError: On a locator identity (no primary key), a missing
            reason, an unsupported expression, unknown columns, or a missing
            or incompatible destination.

    Example:
        logs = _quarantine(cursor, "run-1", identity, dialect, None,
                           "orders", params, True, tables)
    """
    if identity.locator is not None:
        raise ValueError(
            f"quarantine requires {table_name!r} to have a primary key: the "
            "destination copy carries columns, not a physical locator, so rows "
            "are addressed by key only."
        )

    reason = params.get("reason")
    if not isinstance(reason, str) or not reason:
        raise ValueError(
            "quarantine requires params.reason: a non-empty string saying why "
            "the rows move. Evidence without a reason is a mystery with extra steps."
        )

    rule = params.get("rule")
    if not isinstance(rule, dict):
        raise ValueError("quarantine requires params.rule: the rule whose violating rows move.")

    candidates = tables.get(table_name, [])
    if schema_name is not None:
        scoped = [t for t in candidates if t.schema_name == schema_name]
        if not scoped:
            raise ValueError(
                f"quarantine target {schema_name!r}.{table_name!r} was not discovered."
            )
        source = scoped[0]
    else:
        source = candidates[0]

    from_suffix, where, binds = _quarantine_predicate(rule, source, table_name, dialect)

    destination_name = _quarantine_destination(table_name, params)
    destination_schema = schema_name if schema_name is not None else source.schema_name
    destination = next(
        (t for t in tables.get(destination_name, []) if t.schema_name == destination_schema),
        None,
    )
    if destination is None:
        ddl = quarantine_ddl(dialect, source, destination_name)
        raise ValueError(
            f"quarantine destination {destination_schema!r}.{destination_name!r} "
            "does not exist. DQT performs no DDL — create it with:\n\n"
            f"{ddl}"
        )
    required = {c.column_name for c in source.columns} | {
        QUARANTINE_REASON_COLUMN,
        QUARANTINE_AT_COLUMN,
        QUARANTINE_PLAN_COLUMN,
    }
    have = {c.column_name for c in destination.columns}
    missing = sorted(required - have)
    if missing:
        raise ValueError(
            f"quarantine destination {destination_schema!r}.{destination_name!r} "
            f"is missing columns the move needs: {missing}. It must carry the "
            "source table's columns plus the three evidence columns "
            "(dqt_quarantine_reason, dqt_quarantined_at, dqt_plan_id)."
        )

    tbl = dialect.qualified_identifier(source.schema_name, table_name)
    # Explicit projection, for every expression and not only the joined one:
    # a REFERENCE table check joins a derived reference value column, and
    # ``SELECT *`` would carry it into the row dicts — and then into the
    # move's INSERT — as if it were source data. The explicit list is the
    # same row content ``*`` gave for the unjoined expressions.
    projected = ", ".join(dialect.quote_identifier(c.column_name) for c in source.columns)
    rows = _fetch_all_dicts(
        cursor, f"SELECT {projected} FROM {tbl}{from_suffix} WHERE {where}", binds
    )

    destination_ref = dialect.qualified_identifier(destination_schema, destination_name)
    moment = datetime.now(UTC)
    logs: list[CleansingLog] = []
    for row in rows:
        row_key = {name: row[name] for name in identity.key_names()}
        if not dry_run:
            _move_row_to_quarantine(
                cursor,
                dialect,
                tbl,
                identity,
                row,
                destination_ref,
                reason=reason,
                plan_reference=run_id,
                moment=moment,
            )
        logs.append(
            CleansingLog(
                run_id=run_id,
                operation="quarantine",
                schema_name=source.schema_name,
                table_name=table_name,
                column_name=None,
                row_key=row_key,
                before_value=dict(row),
                after_value={
                    "quarantine_table": destination_name,
                    "quarantine_schema": destination_schema,
                    "reason": reason,
                },
            )
        )
    return logs


#: The operations :func:`apply_cleansing` knows how to run. An operation
#: outside this set is reported and skipped, never dispatched.
_KNOWN_CLEANSING_OPERATIONS = frozenset(
    {"standardize", "deduplicate", "lookup_correct", "quarantine"}
)


def _apply_known_operation(
    cursor: Any,
    run_id: str,
    cfg: CleansingConfig,
    identities: dict[str, RowIdentity],
    dialect: Dialect,
    tables: dict[str, list[DiscoveredTable]],
    dry_run: bool,
) -> list[CleansingLog]:
    """Run one known cleansing operation and return its log entries.

    Split out of :func:`apply_cleansing` so the per-config loop stays a loop
    and the operation dispatch lives in one place (S3776). The operations,
    their ``column_name`` guards, and the calls are unchanged; the caller has
    already checked ``cfg.operation`` is in :data:`_KNOWN_CLEANSING_OPERATIONS`,
    so quarantine is the remaining branch.

    Args:
        cursor: Open DBAPI cursor.
        run_id: Pipeline run identifier.
        cfg: The config to apply (a known operation).
        identities: Row identities by table name.
        dialect: Resolved dialect.
        tables: Discovered tables by name.
        dry_run: When True, compute without writing.

    Returns:
        The log entries for this operation.

    Raises:
        ValueError: If a column-bearing operation lacks ``column_name``.

    Example:
        logs = _apply_known_operation(cursor, "run-1", cfg, ids, dialect, tables, True)
    """
    identity = identities[cfg.table_name]
    if cfg.operation == "standardize":
        if not cfg.column_name:
            raise ValueError("standardize requires column_name.")
        return _standardize(
            cursor,
            run_id,
            identity,
            dialect,
            cfg.schema_name,
            cfg.table_name,
            cfg.column_name,
            cfg.params,
            dry_run,
        )
    if cfg.operation == "deduplicate":
        return _deduplicate(
            cursor,
            run_id,
            identity,
            dialect,
            cfg.schema_name,
            cfg.table_name,
            cfg.params,
            dry_run,
        )
    if cfg.operation == "lookup_correct":
        if not cfg.column_name:
            raise ValueError("lookup_correct requires column_name.")
        return _lookup_correct(
            cursor,
            run_id,
            identity,
            dialect,
            cfg.schema_name,
            cfg.table_name,
            cfg.column_name,
            cfg.params,
            dry_run,
        )
    return _quarantine(
        cursor,
        run_id,
        identity,
        dialect,
        cfg.schema_name,
        cfg.table_name,
        cfg.params,
        dry_run,
        tables,
    )


def apply_cleansing(
    run_id: str,
    connection_config: ConnectionConfig,
    configs: list[CleansingConfig],
    dry_run: bool = True,
) -> CleansingResult:
    """Execute a list of cleansing configs against a live database.

    Two independent safety checks gate every call, corresponding to the two
    ways a caller can fail to opt into a write:

    1. **`read_only`.** If ``connection_config.read_only`` is ``True`` (the
       default), this function raises
       :class:`~dqt.exceptions.ReadOnlyViolationError` immediately, before
       opening a connection or building any SQL statement. This check is
       independent of, and in addition to, the connection-layer enforcement
       in :func:`dqt.sql.rules._get_connection` (SQLite ``mode=ro``,
       PostgreSQL ``TRANSACTION READ ONLY``): even if that layer were ever
       bypassed or ported to a driver this check does not know about, this
       one still stands.
    2. **`dry_run`.** Independently of ``read_only``, if *dry_run* is
       ``True`` (the default), this function computes and logs exactly the
       same :class:`CleansingLog` entries it would produce for a real run,
       but never executes an ``UPDATE``/``DELETE`` statement and never
       commits. Pass ``dry_run=False`` to actually apply the changes. There is no
       CLI flag for this: ``dqt profile`` never reaches cleansing, so opting
       in is a programming decision made by a caller of this function, not a
       command-line switch.

    Both defaults are safe: calling this function with only *run_id*,
    *connection_config*, and *configs* neither raises nor writes; it returns
    a preview. Actually writing requires an explicitly writable connection
    (``read_only=False``) *and* an explicit ``dry_run=False``.

    Applies each :class:`CleansingConfig` in order.  Each operation is
    wrapped in a try/except so a single failing config does not abort the
    entire run; errors are collected in :attr:`CleansingResult.errors`.

    When *dry_run* is ``False``, all changes are committed together at the
    end; if an unrecoverable error occurs before commit, the connection is
    rolled back. When *dry_run* is ``True``, the connection is always rolled
    back (nothing was executed that could commit in the first place).

    Args:
        run_id: Unique identifier for the current pipeline run.
        connection_config: Database connection configuration.  Must have
            ``read_only=False`` or this call raises immediately.
        configs: Ordered list of :class:`CleansingConfig` objects to apply.
        dry_run: When ``True`` (the default), compute and log planned
            changes without writing them. When ``False``, execute and
            commit them.

    Returns:
        :class:`CleansingResult` summarising all (planned or applied)
        changes and any errors.

    Raises:
        ReadOnlyViolationError: If ``connection_config.read_only`` is
            ``True``.

    Example::

        from dqt.common.models import ConnectionConfig
        from dqt.sql.cleansing import CleansingConfig, apply_cleansing

        conn_cfg = ConnectionConfig(id="dev", dsn="sqlite:///dev.db", read_only=False)
        result = apply_cleansing(
            run_id="run-001",
            connection_config=conn_cfg,
            configs=[
                CleansingConfig(
                    table_name="users",
                    column_name="email",
                    operation="standardize",
                    params={"case": "lower", "trim": True},
                )
            ],
            dry_run=False,
        )
        print(result.total_changes)
    """
    warnings.warn(
        "apply_cleansing() is superseded by cleanse_plan() / cleanse_apply() / "
        "revert(). It writes a log to memory and returns it, so a caller who "
        "drops the return value loses the before-values permanently and the "
        "change cannot be undone -- the defect DQT-05 exists to fix. The "
        "replacement persists the log against a plan_id and can undo "
        "automatically. See docs/API-STABILITY.md for the removal schedule.",
        DeprecationWarning,
        stacklevel=2,
    )
    if connection_config.read_only:
        raise ReadOnlyViolationError(
            f"Connection '{connection_config.id}' has read_only=True; "
            "apply_cleansing() refuses to build any mutating statement against "
            "it. Set read_only=False on the ConnectionConfig to permit "
            "cleansing writes (dry_run=False is separately required to commit)."
        )

    cleansing_result = CleansingResult(run_id=run_id, dry_run=dry_run)
    tables_modified: set[str] = set()

    dialect = get_dialect_for(connection_config)
    identities, tables = _resolve_identities(connection_config, configs, dialect)

    db_conn = get_connection(connection_config)
    try:
        cursor = db_conn.cursor()

        for cfg in configs:
            if not cfg.enabled:
                continue
            try:
                if cfg.operation not in _KNOWN_CLEANSING_OPERATIONS:
                    cleansing_result.errors.append(
                        f"Unknown cleansing operation '{cfg.operation}' "
                        f"on {cfg.table_name}.{cfg.column_name}; skipped."
                    )
                    continue
                logs = _apply_known_operation(
                    cursor, run_id, cfg, identities, dialect, tables, dry_run
                )

                cleansing_result.log.extend(logs)
                cleansing_result.total_changes += len(logs)
                if logs:
                    tables_modified.add(cfg.table_name)

            except Exception as exc:  # noqa: BLE001
                cleansing_result.errors.append(
                    f"Error in '{cfg.operation}' on {cfg.table_name}.{cfg.column_name}: {exc}"
                )

        if dry_run:
            db_conn.rollback()
        else:
            db_conn.commit()

    except Exception:
        db_conn.rollback()
        raise
    finally:
        db_conn.close()

    cleansing_result.tables_affected = len(tables_modified)
    return cleansing_result


def _resolve_identities(
    connection_config: ConnectionConfig,
    configs: list[CleansingConfig],
    dialect: Dialect,
) -> tuple[dict[str, RowIdentity], dict[str, list[DiscoveredTable]]]:
    """Work out how to address rows, and hand back the one catalogue.

    Discovery runs once per plan rather than once per operation, so several
    configs against one table cost one introspection between them. Quarantine
    destinations join the same discovery: the operation validates its
    destination against the discovered metadata instead of paying for a
    second catalogue read.

    A config that names a schema is matched on schema *and* table. Matching on
    table name alone let a same-named table in a different schema supply the
    row identity -- and therefore the WHERE clause -- of the wrong table, so
    the mutation would land somewhere the config never named. A config that
    names no schema still matches any discovered table of that name, which is
    what an unqualified reference means.

    Args:
        connection_config: Connection to introspect.
        configs: Cleansing operations about to run.
        dialect: Dialect that may offer a physical locator.

    Returns:
        ``(identities, tables)`` — a RowIdentity per table name named by
        *configs*, and every discovered table keyed by name (a list, because
        a name can exist in several schemas).

    Raises:
        ValueError: If a named table does not exist, has no primary key on
            a dialect with no stable locator, or a quarantine config names an
            unusable destination.

    Example:
        identities, tables = _resolve_identities(config, configs, dialect)
    """
    enabled = [cfg for cfg in configs if cfg.enabled]
    wanted = {cfg.table_name for cfg in enabled}
    # Quarantine destinations join the *discovery*, not the *required* set:
    # a missing destination is the operation's finding to report (with the
    # DDL that fixes it), not a missing-config-table error raised here.
    discover_names = set(wanted)
    for cfg in enabled:
        if cfg.operation == "quarantine":
            discover_names.add(_quarantine_destination(cfg.table_name, cfg.params))
    discovered = [
        table for table in discover_schema(connection_config) if table.table_name in discover_names
    ]
    found_names = {table.table_name for table in discovered}
    missing = wanted - found_names
    if missing:
        raise ValueError(
            f"Cleansing was asked to change {sorted(missing)}, which discovery "
            "did not find. Check the table name and the schema the connection "
            "points at."
        )

    identities: dict[str, RowIdentity] = {}
    for cfg in enabled:
        candidates = [t for t in discovered if t.table_name == cfg.table_name]
        if cfg.schema_name is not None:
            scoped = [t for t in candidates if t.schema_name == cfg.schema_name]
            if not scoped:
                raise ValueError(
                    f"Cleansing was asked to change {cfg.schema_name!r}.{cfg.table_name!r}, "
                    f"but discovery found that table name only in "
                    f"{sorted({t.schema_name for t in candidates}) or 'no schema'}. "
                    "Refusing to guess which table a mutation should land on."
                )
            candidates = scoped
        identities[cfg.table_name] = resolve_row_identity(candidates[0], dialect)

    tables: dict[str, list[DiscoveredTable]] = {}
    for table in discovered:
        tables.setdefault(table.table_name, []).append(table)
    return identities, tables


def _compute_changes(
    cursor: Any,
    run_id: str,
    configs: list[CleansingConfig],
    dry_run: bool,
    dialect: Dialect,
    identities: dict[str, RowIdentity],
    tables: dict[str, list[DiscoveredTable]],
) -> list[CleansingLog]:
    """Run every enabled config and collect the rows it would change.

    Args:
        cursor: Open DBAPI cursor.
        run_id: Run the logs are attributed to.
        configs: Cleansing operations to evaluate.
        dry_run: When True, compute without issuing any mutation.
        dialect: Dialect owning quoting, placeholders and row identity.
        identities: How to address rows, keyed by table name.
        tables: The discovered tables, keyed by name — quarantine validates
            its destination against them.

    Returns:
        One :class:`CleansingLog` per row that changed or would change.

    Raises:
        ValueError: If a config omits a column the operation requires.

    Example:
        logs = _compute_changes(cursor, "run-1", configs, dry_run=True,
                                dialect=dialect, identities=identities,
                                tables=tables)
    """
    collected: list[CleansingLog] = []
    for cfg in configs:
        if not cfg.enabled:
            continue
        identity = identities[cfg.table_name]
        if cfg.operation == "standardize":
            if not cfg.column_name:
                raise ValueError("standardize requires column_name.")
            collected += _standardize(
                cursor,
                run_id,
                identity,
                dialect,
                cfg.schema_name,
                cfg.table_name,
                cfg.column_name,
                cfg.params,
                dry_run,
            )
        elif cfg.operation == "deduplicate":
            collected += _deduplicate(
                cursor,
                run_id,
                identity,
                dialect,
                cfg.schema_name,
                cfg.table_name,
                cfg.params,
                dry_run,
            )
        elif cfg.operation == "lookup_correct":
            if not cfg.column_name:
                raise ValueError("lookup_correct requires column_name.")
            collected += _lookup_correct(
                cursor,
                run_id,
                identity,
                dialect,
                cfg.schema_name,
                cfg.table_name,
                cfg.column_name,
                cfg.params,
                dry_run,
            )
        elif cfg.operation == "quarantine":
            collected += _quarantine(
                cursor,
                run_id,
                identity,
                dialect,
                cfg.schema_name,
                cfg.table_name,
                cfg.params,
                dry_run,
                tables,
            )
        else:
            raise ValueError(f"Unknown cleansing operation: {cfg.operation!r}")
    return collected


def _fingerprint(changes: list[CleansingLog]) -> str:
    """Digest the rows a plan targets, as they were when it was computed.

    Covers the row identity and the value found there, so the check catches
    both a row that moved and a value edited underneath the plan.

    Args:
        changes: The planned changes.

    Returns:
        A hex digest.

    Example:
        fingerprint = _fingerprint(plan.changes)
    """
    digest = hashlib.sha256()
    for change in sorted(
        changes, key=lambda c: (c.table_name, str(c.column_name), repr(c.row_key))
    ):
        digest.update(
            repr(
                (change.table_name, change.column_name, change.row_key, change.before_value)
            ).encode("utf-8")
        )
    return digest.hexdigest()


def cleanse_plan(
    connection_config: ConnectionConfig,
    configs: list[CleansingConfig],
    *,
    store: Any,
    run_id: str | None = None,
) -> CleansingPlan:
    """Compute and persist what cleansing would change, mutating nothing.

    Args:
        connection_config: Connection to read from. May be read-only.
        configs: Cleansing operations to plan.
        store: RunStore that persists the plan.
        run_id: Owning pipeline run, or None for an ad hoc call.

    Returns:
        The persisted :class:`CleansingPlan`.

    Example:
        plan = cleanse_plan(config, configs, store=store)
    """
    dialect = get_dialect_for(connection_config)
    identities, tables = _resolve_identities(connection_config, configs, dialect)

    connection = get_connection(connection_config)
    try:
        cursor = connection.cursor()
        # dry_run=True: planning is a read, which is why it works against a
        # read-only connection and why producing a plan from production needs
        # no write authority.
        changes = _compute_changes(cursor, run_id or "", configs, True, dialect, identities, tables)
    finally:
        connection.close()

    plan = CleansingPlan(
        plan_id=f"plan-{uuid.uuid4().hex[:12]}",
        connection_id=connection_config.id,
        configs=configs,
        created_at=datetime.now(UTC),
        changes=changes,
        fingerprint=_fingerprint(changes),
        run_id=run_id,
    )
    store.save_cleansing_plan(plan)
    return plan


def cleanse_apply(
    plan_id: str,
    connection_config: ConnectionConfig,
    *,
    store: Any,
) -> CleansingResult:
    """Execute a previously planned change set.

    Args:
        plan_id: Plan to execute.
        connection_config: Connection to write through. Must not be read-only.
        store: RunStore holding the plan.

    Returns:
        A :class:`CleansingResult` describing what changed.

    Raises:
        ValueError: If the plan is unknown, already applied, or the data has
            drifted since it was planned.
        ReadOnlyViolationError: If the connection is read-only.

    Example:
        result = cleanse_apply(plan.plan_id, config, store=store)
    """
    plan = store.load_cleansing_plan(plan_id)
    if plan is None:
        raise CleansingError(f"No cleansing plan with id {plan_id!r}.")
    if plan.applied_at is not None:
        raise CleansingError(
            f"Plan {plan_id!r} was already applied at {plan.applied_at.isoformat()}. "
            "A plan is a one-shot authorisation: re-running it would write a second "
            "log for the same intent, and the two would disagree about the original "
            "values, making the revert chain ambiguous."
        )
    if connection_config.read_only:
        raise ReadOnlyViolationError(
            f"Connection {connection_config.id!r} has read_only=True; cleanse_apply "
            "refuses to build a mutating statement. Planning is a read and needs no "
            "write authority; applying does."
        )

    dialect = get_dialect_for(connection_config)
    connection = get_connection(connection_config)
    result = CleansingResult(run_id=plan.run_id or "", dry_run=False)
    try:
        cursor = connection.cursor()
        identities, tables = _resolve_identities(connection_config, plan.configs, dialect)
        current = _compute_changes(
            cursor,
            plan.run_id or "",
            plan.configs,
            True,
            dialect,
            identities,
            tables,
        )
        if _fingerprint(current) != plan.fingerprint:
            raise CleansingError(
                f"The data changed since plan {plan_id!r} was computed. Applying it "
                "would record before-values that no longer describe what is there, so "
                "the log would lie and a revert built on it would corrupt rather than "
                "restore. Re-plan against the current state."
            )

        # Replay the reviewed plan rather than recomputing: what was approved
        # is what executes.
        for change in plan.changes:
            table = dialect.qualified_identifier(change.schema_name, change.table_name)
            identity = _identity_from_row_key(change.row_key, dialect)
            binds = identity.bind_values(change.row_key)
            where = identity.where_clause(dialect)

            if change.operation == "deduplicate":
                # A deletion, not a value change. Replaying it as an UPDATE
                # was the defect NEW-U fixed: column_name is None for a
                # table-level operation, so the statement read SET "None" = ?
                # and no deduplicate plan could ever be applied.
                cursor.execute(f"DELETE FROM {table} WHERE {where}", binds)
                continue

            if change.operation == "quarantine":
                # A move, not a value change: the row is INSERTed into the
                # destination (with its evidence) and DELETEd from the source,
                # inside this transaction. The destination was validated at
                # plan time; if it vanished since, the INSERT fails and the
                # rollback below leaves the database as it found it.
                evidence = change.after_value
                if not isinstance(evidence, dict):
                    raise CleansingError(
                        f"Quarantine plan entry for {change.table_name!r} row "
                        f"{change.row_key!r} carries no evidence record; the plan "
                        "was not written by a DQT that could store one."
                    )
                destination_ref = dialect.qualified_identifier(
                    str(evidence["quarantine_schema"]),
                    str(evidence["quarantine_table"]),
                )
                _move_row_to_quarantine(
                    cursor,
                    dialect,
                    table,
                    identity,
                    change.before_value,
                    destination_ref,
                    reason=str(evidence["reason"]),
                    plan_reference=plan_id,
                    moment=datetime.now(UTC),
                )
                continue

            column = dialect.quote_identifier(str(change.column_name))
            cursor.execute(
                f"UPDATE {table} SET {column} = {dialect.parameter_placeholder} WHERE {where}",
                (change.after_value, *binds),
            )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    applied_at = datetime.now(UTC)
    store.save_cleansing_log(plan_id, plan.changes, applied_at)
    store.mark_cleansing_plan_applied(plan_id, applied_at)

    result.log = list(plan.changes)
    result.total_changes = len(plan.changes)
    result.tables_affected = len({c.table_name for c in plan.changes})
    return result


def _reinsert_deleted_row(
    cursor: Any,
    dialect: Dialect,
    qualified_table: str,
    identity: RowIdentity,
    entry: dict[str, Any],
) -> None:
    """Put back a row ``deduplicate`` removed.

    Undoing a deletion is an insert, not an update: there is no row left to
    update, which is what made ``revert`` fail on this operation before
    `NEW-U`. The whole row was captured as ``before_value`` when the plan was
    computed, so every column is written back -- including the ones that were
    NULL, because reinserting only the columns that had values leaves a NULL
    as whatever the column defaults to, which is a different value rather
    than a missing one.

    Args:
        cursor: Open DBAPI cursor.
        dialect: Dialect supplying quoting and the bind placeholder.
        qualified_table: An already-quoted table reference.
        identity: How the row was addressed.
        entry: The log entry recording the deletion.

    Raises:
        ValueError: If the entry has no recorded row, which would mean the
            log cannot restore what it deleted.

    Example:
        _reinsert_deleted_row(cursor, dialect, tbl, identity, entry)
    """
    row = entry["before_value"]
    if not isinstance(row, dict) or not row:
        raise ValueError(
            f"The log entry for a deleted row in {entry['table_name']!r} carries no "
            "row to restore, so the deletion cannot be undone. This plan's log was "
            "written by a DQT that could not store one."
        )

    # A physical locator is not a column, so it must not be written back. A
    # primary key is, and must be.
    excluded = set(identity.key_names()) if identity.locator is not None else set()
    columns = [name for name in row if name not in excluded]
    placeholders = ", ".join([dialect.parameter_placeholder] * len(columns))
    quoted = ", ".join(dialect.quote_identifier(name) for name in columns)
    cursor.execute(
        f"INSERT INTO {qualified_table} ({quoted}) VALUES ({placeholders})",
        tuple(row[name] for name in columns),
    )


def _entry_staleness_problem(cursor: Any, dialect: Dialect, entry: dict[str, Any]) -> str | None:
    """Return one log entry's staleness problem, or None when it is untouched.

    Split out of :func:`_assert_untouched_since_apply` so the two shapes of
    staleness — a moved row that exists again, an edited value — are each
    checked in their own place, and the walk over the entries stays a walk
    (S3776). The SQL and the bind discipline are unchanged: this is the same
    check, per entry.

    Args:
        cursor: Open DBAPI cursor, before any write has been issued.
        dialect: Dialect supplying quoting and the bind placeholder.
        entry: One plan log entry.

    Returns:
        The problem description, or None when the entry still matches the data.

    Example:
        problem = _entry_staleness_problem(cursor, dialect, entry)
    """
    table = dialect.qualified_identifier(entry["schema_name"], entry["table_name"])
    identity = _identity_from_row_key(entry["row_key"], dialect)
    where = identity.where_clause(dialect)
    binds = identity.bind_values(entry["row_key"])

    if entry["operation"] in ("deduplicate", "quarantine"):
        # A moved or deleted row that exists again would be inserted a
        # second time by the undo — the same exposure, whichever operation
        # emptied the row.
        verb = "moved" if entry["operation"] == "quarantine" else "deleted"
        cursor.execute(f"SELECT 1 FROM {table} WHERE {where}", binds)
        if cursor.fetchone() is not None:
            return (
                f"{entry['table_name']} row {entry['row_key']!r}: the plan "
                f"{verb} this row and it exists again; reverting would "
                "insert a second copy"
            )
        return None

    column = dialect.quote_identifier(str(entry["column_name"]))
    # One comparison, at most one bind, and the bind always sits next to
    # the column so its type is inferable. The first version of this
    # check bound the value twice — once for `= ?`, once for `? IS NULL`
    # — and PostgreSQL refused the second position outright: the live
    # CI failed the cleansing round trip with IndeterminateDatatype on
    # $3, where SQLite and SQL Server do not care. A NULL planned value
    # needs no parameter at all; the column-side IS NULL says it.
    if entry["after_value"] is None:
        cursor.execute(
            f"SELECT 1 FROM {table} WHERE {where} AND {column} IS NULL",
            binds,
        )
    else:
        cursor.execute(
            f"SELECT 1 FROM {table} WHERE {where} AND {column} = {dialect.parameter_placeholder}",
            (*binds, entry["after_value"]),
        )
    if cursor.fetchone() is None:
        return (
            f"{entry['table_name']}.{entry['column_name']} row "
            f"{entry['row_key']!r}: the value is no longer what the plan "
            "wrote (it was edited, or the row is gone)"
        )
    return None


def _assert_untouched_since_apply(
    cursor: Any,
    dialect: Dialect,
    entries: list[dict[str, Any]],
) -> None:
    """Refuse a revert whose log no longer describes the live data.

    ``cleanse_apply`` refuses a plan whose fingerprint has drifted from the
    data since it was computed. ``revert`` has the same exposure in reverse:
    between apply and revert someone can edit the rows the plan wrote, and
    replaying the log would overwrite those edits with the recorded
    before-values -- destroying work that exists in no log, while reporting
    success. This check is NEW-N (``docs/BACKLOG.md``).

    It runs before anything is written and costs one SELECT per log entry,
    addressed through the row identity (the primary key where the table has
    one), so the cost grows with the plan's change count, not with the table
    size.

    Two shapes of staleness are caught:

    - a value change whose column no longer holds the value the plan wrote.
      The comparison happens in SQL, so the column's own affinity governs it
      -- the same rules that governed the write. A planned NULL is matched
      with a column-side ``IS NULL`` and no bound parameter; a non-NULL
      planned value is matched with a single ``=`` bind, whose type
      PostgreSQL infers from the column. A row edited to NULL is caught
      either way: ``NULL = ?`` is never true.
    - a deleted row that exists again. Undoing a deletion is an INSERT; if
      the row is back, reinserting would create a second copy of it.

    Args:
        cursor: Open DBAPI cursor, before any write has been issued.
        dialect: Dialect supplying quoting and the bind placeholder.
        entries: The plan's log entries, oldest first.

    Raises:
        CleansingError: If any entry no longer matches the data, naming up to
            five of the changed entries and counting the rest.

    Example:
        _assert_untouched_since_apply(cursor, dialect, entries)
    """
    problems: list[str] = []
    for entry in entries:
        problem = _entry_staleness_problem(cursor, dialect, entry)
        if problem is not None:
            problems.append(problem)

    if problems:
        shown = "; ".join(problems[:5])
        remainder = len(problems) - 5
        more = f" (and {remainder} more)" if remainder > 0 else ""
        raise CleansingError(
            "The data changed after this plan was applied, so reverting it "
            "would overwrite those later edits with the plan's before-values "
            "-- work that exists in no log. Refusing; nothing was written. "
            f"Changes found: {shown}{more}. "
            "A revert restores exactly what the plan wrote and nothing else; "
            "to keep the later edits, do not revert. If the plan itself must "
            "be undone, reconcile the two by hand first."
        )


def revert(
    plan_id: str,
    connection_config: ConnectionConfig,
    *,
    store: Any,
) -> CleansingResult:
    """Replay a plan's log backwards, restoring the prior values.

    Refuses, before writing anything, if the data changed after the plan was
    applied: reverting a plan whose rows were edited since would overwrite
    those edits with the recorded before-values. The check is the revert-side
    mirror of ``cleanse_apply``'s fingerprint guard, and is held by
    ``tests/unit/sql/test_revert_stale_check.py`` (NEW-N).

    Args:
        plan_id: Plan to undo.
        connection_config: Connection to write through.
        store: RunStore holding the plan and its log.

    Returns:
        A :class:`CleansingResult` describing what was restored.

    Raises:
        CleansingError: If the plan is unknown, was never applied, or the
            data changed after it was applied. (A subclass of ``ValueError``,
            which is what these conditions raised before `DQT-09`.)
        ReadOnlyViolationError: If the connection is read-only.

    Example:
        revert(plan.plan_id, config, store=store)
    """
    plan = store.load_cleansing_plan(plan_id)
    if plan is None:
        raise CleansingError(f"No cleansing plan with id {plan_id!r}.")
    if plan.applied_at is None:
        raise CleansingError(f"Plan {plan_id!r} has not been applied, so there is nothing to undo.")
    if connection_config.read_only:
        raise ReadOnlyViolationError(
            f"Connection {connection_config.id!r} has read_only=True; revert writes."
        )

    entries = store.load_cleansing_log(plan_id)
    dialect = get_dialect_for(connection_config)
    connection = get_connection(connection_config)
    result = CleansingResult(run_id=plan.run_id or "", dry_run=False)
    try:
        cursor = connection.cursor()
        # NEW-N: the check runs before the first write, so a refusal leaves
        # the database exactly as the post-apply state found it.
        _assert_untouched_since_apply(cursor, dialect, entries)
        # Backwards: the last change made is the first undone, so overlapping
        # edits to one row unwind in the order they were applied.
        for entry in reversed(entries):
            table = dialect.qualified_identifier(entry["schema_name"], entry["table_name"])
            identity = _identity_from_row_key(entry["row_key"], dialect)

            if entry["operation"] == "deduplicate":
                _reinsert_deleted_row(cursor, dialect, table, identity, entry)
                continue

            if entry["operation"] == "quarantine":
                # The row goes back from the log (the audit trail is the
                # source of truth, so a revert works even if the destination
                # table was altered or dropped since), and the destination
                # copy is removed by the same key. A missing destination row
                # deletes zero rows — the log already restored the data.
                _reinsert_deleted_row(cursor, dialect, table, identity, entry)
                evidence = entry["after_value"]
                destination = dialect.qualified_identifier(
                    str(evidence["quarantine_schema"]),
                    str(evidence["quarantine_table"]),
                )
                cursor.execute(
                    f"DELETE FROM {destination} WHERE {identity.where_clause(dialect)}",
                    identity.bind_values(entry["row_key"]),
                )
                continue

            column = dialect.quote_identifier(str(entry["column_name"]))
            cursor.execute(
                f"UPDATE {table} SET {column} = {dialect.parameter_placeholder} "
                f"WHERE {identity.where_clause(dialect)}",
                (entry["before_value"], *identity.bind_values(entry["row_key"])),
            )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    result.total_changes = len(entries)
    result.tables_affected = len({e["table_name"] for e in entries})
    return result


__all__ = [
    "CleansingConfig",
    "CleansingLog",
    "CleansingPlan",
    "CleansingResult",
    "apply_cleansing",
    "cleanse_apply",
    "cleanse_plan",
    "quarantine_ddl",
    "revert",
]
