"""
dqt.suggest
===========

Candidate rule generation from a profile — the engine behind
``dqt suggest-rules``.

Profiling describes; rules judge. This module closes the gap between the
two by reading what the profile already measured and proposing the rules
that would *keep* it measured: a column with no NULLs today is a column
whose NOT NULL rule is worth keeping; a column whose values are a handful
of strings is a column whose value set is a contract waiting to be written
down; a numeric column with observed bounds is a column whose RANGE the
data itself can supply.

The design is borrowed from Deequ's constraint suggestions (Apache-2.0:
RetainCompleteness, UniqueIfApproximatelyUnique, CategoricalRange,
HasMin/HasMax — re-expressed here in DQT's closed set) and dqx's
semantic-aware profiling (design study only — its license forbids code
reuse): a column classified as unique is not also proposed as an enum,
because the two suggestions would contradict, and a contradiction in a
review file is a contradiction the reviewer resolves by deleting both.

What the output is, stated plainly: **a rule file for a human to review.**
Nothing here is applied. Suggestions carry ``severity: "warning"`` — the
reviewer escalates what they accept — and the file is only useful once a
DBA has read it. Auto-applying a machine's guesses about a production
schema is the opposite of everything this repository does.

v1 boundaries, recorded so they are not mistaken for oversights:

- **String enums only.** A REFERENCE rule compares column values against
  string parameters. On SQLite that works for numeric columns too — the
  column's affinity coerces the parameters (verified empirically) — but
  the coercion is engine-dependent and unverified on PostgreSQL and SQL
  Server, so numeric and float enums are skipped rather than proposed on
  a maybe.
- **No FRESHNESS suggestions.** A freshness threshold has no defensible
  default (a nightly batch and a streaming feed disagree by orders of
  magnitude), and inventing one would be the plausible-but-wrong this
  module must not emit.
- **No type rules.** The closed set has no type expression, so
  RetainType has nowhere to land.
- **One extra read per enum candidate.** The profile's distinct count
  bounds which columns are fetched; the fetch is a DISTINCT scan of that
  column, and a Python-side guard skips the suggestion when the truth
  exceeds the bound (an approximate count on SQL Server, or a table that
  moved between the profile pass and the fetch).
- **Table patterns, not schemas.** Suggested scopes carry
  ``table_pattern`` only, like every documented rule example; a database
  holding the same table name in two schemas needs the reviewer to narrow
  it.

Two follow-ups sit on top of the v1 profile path:

- **Store mode.** :func:`suggest_rules_from_store` derives from the most
  recent run's *stored* column statistics — the same pure derivation, no
  live profile. The store holds measurements, not values, so it proposes
  NOT NULL / UNIQUE / RANGE keep-rules and never REFERENCE: an enum
  listing is data the store deliberately does not carry.
- **Two output formats.** :func:`render_rules` writes the review file as
  JSON (the original format) or YAML — the format rule files in this
  ecosystem are written in, and the one a DBA reviews and edits. Persian
  values are never escaped and rule order is preserved in both.

Example:
    from dqt.common.models import ConnectionConfig
    from dqt.suggest import suggest_rules
    from dqt.sql.schema_discovery import discover_schema

    config = ConnectionConfig(id="dev", dsn="sqlite:///dev.db")
    rules = suggest_rules(config, discover_schema(config))
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from dqt.common.models import ConnectionConfig, ProfilingConfig
from dqt.common.storage import RunStore
from dqt.sql._connect import get_connection, get_dialect_for
from dqt.sql.dialects.base import Dialect
from dqt.sql.profiling import ColumnProfile, SqlProfiler
from dqt.sql.schema_discovery import DiscoveredTable

#: The most distinct values a column may hold to be suggested as an inline
#: REFERENCE rule. Above this, the "enum" is not a contract a human can
#: review at a glance, and the rule file stops being readable.
ENUM_MAX_VALUES = 20

#: Every suggestion carries this severity: they are proposals, and the
#: reviewer escalates what they accept. A suggestion that arrives already
#: marked "critical" has made a decision that is not theirs.
SUGGESTED_SEVERITY = "warning"


def _rule_name(table_name: str, column_name: str, expression: str) -> str:
    """Build the deterministic, slug-shaped name of one suggested rule.

    ``RuleConfig``'s name is a slug with no spaces; table and column names
    from the wild sometimes carry spaces or punctuation, so the name is
    sanitised rather than passed through. The slug carries table, column
    and expression, so two suggestions for one column never collide and a
    reviewer can read the name.

    Args:
        table_name: The table the rule targets.
        column_name: The column the rule targets.
        expression: The rule's expression keyword.

    Returns:
        A non-empty slug.

    Example:
        assert _rule_name("customers", "email", "NOT NULL")
        == "customers_email_not_null"
    """
    raw = f"{table_name}_{column_name}_{expression.lower()}"
    slug = re.sub(r"[^A-Za-z0-9]+", "_", raw).strip("_")
    return slug or expression.lower().replace(" ", "_")


def _numeric_bounds(profile: ColumnProfile) -> tuple[float, float] | None:
    """The observed min/max when the column is genuinely numeric.

    The mean is the gate: it is present only for a type the dialect says
    it can genuinely average, which is exactly the set a RANGE bound makes
    sense over. A Decimal bound becomes a float — the file is JSON, and
    the reviewer sees a number they can widen; exact money ranges are the
    reviewer's call, not the suggestion's. Booleans are refused: ``True``
    is not a quantity.

    Args:
        profile: The column's profile.

    Returns:
        ``(min, max)`` as floats, or ``None`` when no RANGE is suggested.

    Example:
        assert _numeric_bounds(profile) is None  # a TEXT column
    """
    if profile.mean_value is None or profile.min_value is None or profile.max_value is None:
        return None
    bounds: list[float] = []
    for value in (profile.min_value, profile.max_value):
        if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
            return None
        bounds.append(float(value))
    return bounds[0], bounds[1]


def _derive(profile: ColumnProfile, *, max_enum_values: int) -> tuple[list[dict[str, Any]], bool]:
    """What one column's profile suggests, before any values are fetched.

    Pure: no database, no connection. The enum candidate flag says whether
    a values fetch could turn this column into a REFERENCE suggestion;
    the fetch itself is the orchestrator's job because it needs a cursor.

    The conflict rule that shapes the flag: a column whose distinct count
    equals its row count is a key, and is never an enum candidate — an
    enum listing every value is a constraint that flags nothing while
    looking like one, and UNIQUE already says it better.

    Args:
        profile: The column's profile.
        max_enum_values: The enum cap (see :data:`ENUM_MAX_VALUES`).

    Returns:
        ``(rules, enum_candidate)`` — complete rule dicts ready to emit,
        and whether the column might become a REFERENCE suggestion.

    Example:
        rules, candidate = _derive(profile, max_enum_values=20)
    """
    rules: list[dict[str, Any]] = []
    if profile.row_count <= 0:
        return rules, False

    scope = {"table_pattern": profile.table_name, "column_pattern": profile.column_name}

    def rule(expression: str, dimension: str, params: dict[str, Any]) -> dict[str, Any]:
        return {
            "name": _rule_name(profile.table_name, profile.column_name, expression),
            "dimension": dimension,
            "severity": SUGGESTED_SEVERITY,
            "scope": scope,
            "expression": expression,
            "params": params,
        }

    if profile.null_count == 0:
        rules.append(rule("NOT NULL", "completeness", {}))

    distinct = profile.distinct_count
    if distinct is not None and distinct == profile.row_count:
        rules.append(rule("UNIQUE", "uniqueness", {}))

    bounds = _numeric_bounds(profile)
    if bounds is not None:
        rules.append(rule("RANGE", "validity", {"min": bounds[0], "max": bounds[1]}))

    enum_candidate = distinct is not None and 2 <= distinct <= min(
        max_enum_values, profile.row_count - 1
    )
    return rules, enum_candidate


def _fetch_enum_values(
    cursor: Any,
    dialect: Dialect,
    profile: ColumnProfile,
    column_name: str,
    max_enum_values: int,
) -> list[str] | None:
    """Fetch a candidate column's distinct non-NULL values, or None.

    ``None`` means "no REFERENCE suggestion for this column", for one of
    three honest reasons: the truth exceeded the profile's bound (an
    approximate distinct count on SQL Server, or a table that moved
    between the two passes); the column is empty; or its values are not
    all strings — the boundary documented in the module docstring, where
    a stringified reference list is compared against non-text columns by
    a coercion that is engine-dependent.

    The statement rides the dialect's projection assembler with a DISTINCT
    expression: no row limit is applied, so T-SQL's DISTINCT-before-TOP
    ordering never arises, and the bound is the profile's distinct count
    plus the guard above.

    Args:
        cursor: An open DBAPI cursor.
        dialect: Resolved dialect.
        profile: The column's profile (schema and table naming).
        column_name: The column to read.
        max_enum_values: The cap the fetched list must stay within.

    Returns:
        The distinct values when every one is a string and the count is
        within the cap; otherwise ``None``.

    Example:
        values = _fetch_enum_values(cursor, dialect, profile, "status", 20)
    """
    table = dialect.qualified_identifier(profile.schema_name, profile.table_name)
    quoted = dialect.quote_identifier(column_name)
    statement = dialect.select_aggregates_sql(
        table,
        [f"DISTINCT {quoted}"],
        where_clause=f"{quoted} IS NOT NULL",
    )
    cursor.execute(statement)
    values = [row[0] for row in cursor.fetchall()]
    if len(values) > max_enum_values:
        return None
    if not values or not all(isinstance(value, str) for value in values):
        return None
    return values


def suggest_rules(
    connection_config: ConnectionConfig,
    tables: Sequence[DiscoveredTable],
    *,
    max_enum_values: int = ENUM_MAX_VALUES,
    discover_dependencies: bool = False,
) -> list[dict[str, Any]]:
    """Profile the tables and derive the candidate rules a DBA should review.

    The single entry point. It profiles through the same single-pass
    :class:`~dqt.sql.profiling.SqlProfiler` the pipeline uses, derives each
    column's suggestions purely, and fetches values only for enum
    candidates — so the extra reads are proportional to the candidate
    columns, not the table count.

    Two connections are opened per call: the profiler opens and closes its
    own (its API takes a config, not a connection), and the enum fetches
    read through a second. That is the advisory tool's shape, not the
    rules engine's one-scan-per-table contract; nothing here runs against
    a production gate.

    Args:
        connection_config: Connection to profile through. Read-only is the
            default and the point: suggestions never write.
        tables: Discovered tables to profile.
        max_enum_values: The enum cap; override only for tests or a
            deliberately different readability budget.
        discover_dependencies: Run dependency discovery (parity DQT-12) and
            add a ``UNIQUE_TOGETHER`` candidate for every discovered composite
            unique key — the one suggestion the per-column derive cannot make.
            Off by default; discovery scans column pairs, so it costs queries.

    Returns:
        Rule dicts in emission order — table order, then column order,
        then expression — ready to be written as a ``{"rules": [...]}``
        file for review.

    Raises:
        ValueError: If *max_enum_values* is not at least 1.

    Example:
        rules = suggest_rules(config, discover_schema(config))
    """
    if max_enum_values < 1:
        raise ValueError(f"max_enum_values must be at least 1, got {max_enum_values}.")

    profiles = SqlProfiler(
        connection_config,
        profiling=ProfilingConfig(discover_dependencies=discover_dependencies),
    ).profile_tables(list(tables))
    dialect = get_dialect_for(connection_config)

    suggestions: list[dict[str, Any]] = []
    connection = get_connection(connection_config)
    try:
        cursor = connection.cursor()
        for profile in profiles:
            for column in profile.columns:
                rules, enum_candidate = _derive(column, max_enum_values=max_enum_values)
                suggestions.extend(rules)
                if not enum_candidate:
                    continue
                values = _fetch_enum_values(
                    cursor, dialect, column, column.column_name, max_enum_values
                )
                if values is None:
                    continue
                suggestions.append(
                    {
                        "name": _rule_name(column.table_name, column.column_name, "REFERENCE"),
                        "dimension": "validity",
                        "severity": SUGGESTED_SEVERITY,
                        "scope": {
                            "table_pattern": column.table_name,
                            "column_pattern": column.column_name,
                        },
                        "expression": "REFERENCE",
                        "params": {"values": values},
                    }
                )
            # Parity DQT-12: a discovered composite unique key is a
            # UNIQUE_TOGETHER candidate — the one suggestion the per-column
            # derive cannot make, because it sees one column at a time.
            for ucc in profile.unique_column_combinations:
                if len(ucc.columns) < 2:
                    continue
                label = "_".join(ucc.columns)
                suggestions.append(
                    {
                        "name": _rule_name(profile.table_name, label, "UNIQUE_TOGETHER"),
                        "dimension": "consistency",
                        "severity": SUGGESTED_SEVERITY,
                        "scope": {"table_pattern": profile.table_name},
                        "expression": "UNIQUE_TOGETHER",
                        "params": {"columns": list(ucc.columns)},
                    }
                )
    finally:
        connection.close()

    return suggestions


def render_rules(rules: Sequence[dict[str, Any]], fmt: str = "json") -> str:
    """Render suggested rules as the payload of a review file.

    Args:
        rules: Rule dicts in emission order — what :func:`suggest_rules`
            and :func:`suggest_rules_from_store` return.
        fmt: ``"json"`` (the original format) or ``"yaml"`` — the format
            rule files in this ecosystem are written in.

    Returns:
        The file payload: a ``{"rules": [...]}`` document. JSON carries a
        trailing newline; YAML preserves rule order and writes non-ASCII
        values as themselves — a Persian enum value is data, not an
        escape sequence, in the one file a DBA is meant to read.

    Raises:
        ValueError: If *fmt* is neither ``"json"`` nor ``"yaml"``.

    Example:
        >>> print(render_rules([], "json"), end="")
        {
          "rules": []
        }
        >>> render_rules([], "yaml")
        'rules: []\\n'
    """
    if fmt == "json":
        return json.dumps({"rules": list(rules)}, indent=2) + "\n"
    if fmt == "yaml":
        import yaml as _yaml  # hard runtime dependency; lazy like config_loader's

        return _yaml.safe_dump(
            {"rules": list(rules)},
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
        )
    raise ValueError(f"Unknown format {fmt!r}; expected 'json' or 'yaml'.")


def suggest_rules_from_store(store: RunStore) -> list[dict[str, Any]]:
    """Derive keep-rule candidates from the most recent run's stored metrics.

    The store holds measurements, not values: a column's distinct *values*
    were never persisted (nor should they be — an enum listing is data,
    and the store is an audit artifact). So this mode proposes the rules
    the stored statistics already support — NOT NULL for complete columns,
    UNIQUE for keys, RANGE for numeric bounds — through the same pure
    derivation the live path uses, and proposes **no REFERENCE rules**.
    For enum suggestions, profile live.

    The most recent run is the newest by ``started_at`` across the whole
    store, whatever its status: a partial run still measured what it
    measured, and its column statistics are the best available evidence.
    Metrics without column-level statistics (table-level rows, rows whose
    metadata carries no integer null/row counts) contribute nothing.

    Args:
        store: A :class:`~dqt.common.storage.RunStore` with at least one
            run.

    Returns:
        Rule dicts in ``load_metrics``' ordering (schema, table, column),
        ready for :func:`render_rules`.

    Raises:
        ValueError: If the store holds no runs.

    Example:
        suggestions = suggest_rules_from_store(RunStore("dqt_runs.db"))
    """
    runs = store.load_runs(limit=1)
    if not runs:
        raise ValueError("The store holds no runs; profile live to get suggestions.")

    suggestions: list[dict[str, Any]] = []
    for row in store.load_metrics(runs[0]["run_id"], dimension="completeness"):
        if not row["column_name"]:
            continue
        metadata = row["metadata"] or {}
        row_count = metadata.get("row_count")
        null_count = metadata.get("null_count")
        if not isinstance(row_count, int) or not isinstance(null_count, int):
            continue
        profile = ColumnProfile(
            schema_name=row["schema_name"] or "",
            table_name=row["table_name"],
            column_name=row["column_name"],
            null_count=null_count,
            row_count=row_count,
            # data_type is not stored in metric metadata; the derivation
            # never reads it, and an empty string records that honestly
            # rather than inventing a type.
            data_type="",
            min_value=metadata.get("min_value"),
            max_value=metadata.get("max_value"),
            mean_value=metadata.get("mean_value"),
            distinct_count=metadata.get("distinct_count"),
            normalized_distinct_count=None,
            distinct_is_approximate=bool(metadata.get("distinct_is_approximate", False)),
        )
        rules, _enum_candidate = _derive(profile, max_enum_values=ENUM_MAX_VALUES)
        suggestions.extend(rules)
    return suggestions


__all__ = [
    "ENUM_MAX_VALUES",
    "SUGGESTED_SEVERITY",
    "render_rules",
    "suggest_rules",
    "suggest_rules_from_store",
]
