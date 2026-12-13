"""Which columns go missing together (`F11`).

Profiling reports how much is missing, per column. This reports what is
missing *with* what, and they answer different questions. Three columns each
20% NULL might be one upstream feed dropping all three from the same fifth
of the rows, or three unrelated gaps -- and the null counts are identical
either way.

**The boundary with `missingly`.** `AGENTS.md` forbids re-implementing that
package's algorithms. The line:

- `missingly` **infers the mechanism**: whether the missingness is random.
  That is a statistical inference over a DataFrame, which is what
  :mod:`dqt.bridges.missingly` samples rows for.
- This module **counts co-occurrence**: a ``GROUP BY`` over a per-row
  null-signature, computed inside the database, materialising nothing.

Describing a pattern is not inferring a mechanism. DQT reports the pattern;
missingly explains it.

Example:
    patterns = missingness_patterns(connection_config, table, config)
"""

from __future__ import annotations

from dataclasses import dataclass

from dqt.common.models import ConnectionConfig, MissingnessConfig
from dqt.sql._connect import get_connection, get_dialect_for
from dqt.sql.schema_discovery import DiscoveredTable

__all__ = ["MissingnessPattern", "missingness_patterns"]


@dataclass(frozen=True, slots=True)
class MissingnessPattern:
    """One combination of columns that are NULL in the same rows.

    Attributes:
        columns: The columns missing together, in table order.
        row_count: How many rows have exactly this combination missing.

    Example:
        pattern = MissingnessPattern(columns=("email", "phone"), row_count=3)
    """

    columns: tuple[str, ...]
    row_count: int


def missingness_patterns(
    connection_config: ConnectionConfig,
    table: DiscoveredTable,
    config: MissingnessConfig,
) -> list[MissingnessPattern]:
    """Return the most common combinations of simultaneously-missing columns.

    Args:
        connection_config: Connection to read through. May be read-only.
        table: The table to examine.
        config: How many patterns to return.

    Returns:
        Patterns, most common first. Rows missing nothing, and patterns of a
        single column, are excluded.

    Example:
        patterns = missingness_patterns(connection_config, table, config)
    """
    nullable = [column for column in table.columns if not column.is_primary_key]
    if len(nullable) < 2:
        # A pattern needs at least two columns to say anything the null count
        # does not already say.
        return []

    dialect = get_dialect_for(connection_config)
    qualified = dialect.qualified_identifier(table.schema_name, table.table_name)

    # A per-row flag: '1' where the column is NULL, '0' where it is not.
    #
    # These are grouped as expressions rather than concatenated into one
    # signature string. Concatenation needs an operator, and the operator is
    # dialect-specific -- `||` on SQLite and PostgreSQL, `+` on SQL Server --
    # so building it here would put a dialect branch in a facet module, which
    # is exactly what the dialect layer exists to prevent. Grouping by the
    # flag expressions is standard SQL on all three.
    #
    # It keeps the property the signature string was for: what comes back is
    # flags, never column *values*. Grouping by the columns themselves would
    # send every row's data back for every group; grouping by whether each is
    # NULL sends one character per column.
    marks = [
        f"CASE WHEN {dialect.quote_identifier(column.column_name)} IS NULL THEN '1' ELSE '0' END"
        for column in nullable
    ]
    grouped = (
        f"SELECT {', '.join([*marks, 'COUNT(*) AS dqt_rows'])} "
        f"FROM {qualified} "
        f"GROUP BY {', '.join(marks)}"
    )

    # The row limit and its placement are the dialect's, not a suffix appended
    # here: T-SQL has no trailing LIMIT at all, and `AGENTS.md` requires
    # evidence to stay bounded. A wide table admits exponentially many
    # patterns. The grouping is a derived table so that every dialect bounds
    # it with the syntax it actually has.
    statement = dialect.limited_select_sql(
        f"({grouped}) AS dqt_grouped",
        ["*"],
        limit=int(config.top_patterns),
        order_by=["dqt_rows DESC"],
    )

    connection = get_connection(connection_config)
    try:
        rows = connection.execute(statement).fetchall()
    finally:
        connection.close()

    patterns: list[MissingnessPattern] = []
    for row in rows:
        flags = [str(value) for value in row[: len(nullable)]]
        columns = tuple(
            column.column_name for column, flag in zip(nullable, flags, strict=True) if flag == "1"
        )
        # Rows missing nothing are the largest group on a healthy table, and
        # a single missing column is what the null count already reports.
        if len(columns) < 2:
            continue
        patterns.append(MissingnessPattern(columns=columns, row_count=int(row[-1])))
    return patterns
