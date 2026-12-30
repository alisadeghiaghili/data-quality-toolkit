"""SQL-native candidate key and functional dependency discovery (DQT-12).

Clean-room, set-based SQL only — no AGPL discovery code, no row-by-row
loops. Two questions are asked of a table:

* **Unique Column Combinations (UCC).** Which single columns, and which
  pairs of columns, are unique across the table? A column set is a UCC when
  every row's combination is distinct: ``COUNT(*)`` equals the number of
  distinct combinations (one bounded query for a single column, one bounded
  distinct-subquery for a pair). v1 reports unique combinations (superkeys);
  it does not yet prune to the minimal ones, and an empty table has none.

* **Functional dependencies ``X -> Y``.** For each ordered pair of distinct
  single columns, the g1 violation ratio: the number of distinct ``(X, Y)``
  pairs *beyond* the one each ``X`` is allowed. Zero means the dependency
  holds (every ``X`` maps to exactly one ``Y``); a positive number is the
  exact count of extra mappings, which is the violation count a DBA reviews.

**Cost.** Discovery scans the column pairs, so it is bounded by
``max_columns`` (a table over the cap is refused by name — the scan is
quadratic in the column count). Each pair is one aggregate query; the row
count and each ``COUNT(DISTINCT X)`` are computed once and reused.

**NULLs.** v1 does not special-case them. ``COUNT(DISTINCT X)`` skips NULL
``X`` while the distinct-pair subquery keeps a NULL combination, so a
determinant or dependent riddled with NULLs can report a misleading count —
a column that is mostly NULL is a data-quality question in its own right,
not one this module silently redefines.

Example:
    fds = discover_functional_dependencies(conn, table, dialect)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from dqt.exceptions import RuleEvaluationError
from dqt.sql.dialects.base import Dialect
from dqt.sql.schema_discovery import DiscoveredTable


@dataclass(frozen=True, slots=True)
class UniqueColumnCombination:
    """A column set whose values are unique across the table.

    Attributes:
        columns: The combination's columns, in discovery order — one column
            for a single-column UCC, two for a pair.
        row_count: The table's row count, carried so a reader can see the
            uniqueness was measured against a real population.

    Example:
        ucc = UniqueColumnCombination(columns=("order_id", "line_no"), row_count=3)
    """

    columns: tuple[str, ...]
    row_count: int


@dataclass(frozen=True, slots=True)
class FunctionalDependency:
    """A discovered ``X -> Y`` functional dependency and its violation count.

    Attributes:
        determinant: The ``X`` side — a one-column tuple in v1.
        dependent: The ``Y`` side — a one-column tuple in v1.
        violations: The g1 count: distinct ``(X, Y)`` pairs beyond the one per
            ``X``. ``0`` means the dependency holds; ``n`` is the exact number
            of extra mappings that break it.
        row_count: The table's row count the violations were measured against.

    Example:
        fd = FunctionalDependency(
            determinant=("zip_code",), dependent=("city",), violations=0, row_count=3
        )
    """

    determinant: tuple[str, ...]
    dependent: tuple[str, ...]
    violations: int
    row_count: int


def _check_column_cap(table: DiscoveredTable, max_columns: int) -> None:
    """Refuse a table whose column count makes the pair scan too wide.

    Args:
        table: The table to be discovered.
        max_columns: The column cap.

    Raises:
        RuleEvaluationError: If the table has more than *max_columns* columns.

    Example:
        _check_column_cap(table, 15)
    """
    if len(table.columns) > max_columns:
        raise RuleEvaluationError(
            f"'{table.table_name}' has {len(table.columns)} columns, over the "
            f"max of {max_columns} for dependency discovery: the pair scan is "
            "quadratic in the column count, so the cap keeps the cost bounded."
        )


def _row_count(conn: Any, qualified_table: str) -> int:
    """Return the table's row count.

    Args:
        conn: An open connection.
        qualified_table: The already-qualified table reference.

    Returns:
        The number of rows.

    Example:
        n = _row_count(conn, '"orders"')
    """
    row = conn.execute(f"SELECT COUNT(*) FROM {qualified_table}").fetchone()
    return int(row[0])


def discover_unique_column_combinations(
    conn: Any,
    table: DiscoveredTable,
    dialect: Dialect,
    *,
    max_columns: int = 15,
) -> list[UniqueColumnCombination]:
    """Discover the table's single- and two-column unique combinations.

    Args:
        conn: An open connection to the table's database.
        table: The table to discover.
        dialect: Resolved dialect, for quoting.
        max_columns: The column cap; a wider table is refused by name.

    Returns:
        The unique column combinations, singles before pairs, each in
        discovery (column) order. Empty for an empty table.

    Raises:
        RuleEvaluationError: If the table is over the column cap.

    Example:
        uccs = discover_unique_column_combinations(conn, table, dialect)
    """
    _check_column_cap(table, max_columns)
    qualified = dialect.qualified_identifier(table.schema_name, table.table_name)
    row_count = _row_count(conn, qualified)
    if row_count == 0:
        return []

    columns = [column.column_name for column in table.columns]
    uccs: list[UniqueColumnCombination] = []

    for single in columns:
        quoted = dialect.quote_identifier(single)
        distinct = conn.execute(f"SELECT COUNT(DISTINCT {quoted}) FROM {qualified}").fetchone()[0]
        if int(distinct) == row_count:
            uccs.append(UniqueColumnCombination(columns=(single,), row_count=row_count))

    for index, first in enumerate(columns):
        quoted_first = dialect.quote_identifier(first)
        for second in columns[index + 1 :]:
            quoted_second = dialect.quote_identifier(second)
            distinct = conn.execute(
                f"SELECT COUNT(*) FROM (SELECT DISTINCT {quoted_first}, {quoted_second} "
                f"FROM {qualified})"
            ).fetchone()[0]
            if int(distinct) == row_count:
                uccs.append(UniqueColumnCombination(columns=(first, second), row_count=row_count))
    return uccs


def discover_functional_dependencies(
    conn: Any,
    table: DiscoveredTable,
    dialect: Dialect,
    *,
    max_columns: int = 15,
) -> list[FunctionalDependency]:
    """Discover the table's ``X -> Y`` functional dependencies, with counts.

    Every ordered pair of distinct single columns is checked; the result
    carries the g1 violation count for each, so a caller can keep the
    holding dependencies (``violations == 0``) or review the broken ones.

    Args:
        conn: An open connection to the table's database.
        table: The table to discover.
        dialect: Resolved dialect, for quoting.
        max_columns: The column cap; a wider table is refused by name.

    Returns:
        One :class:`FunctionalDependency` per ordered column pair, in
        discovery order.

    Raises:
        RuleEvaluationError: If the table is over the column cap.

    Example:
        fds = discover_functional_dependencies(conn, table, dialect)
    """
    _check_column_cap(table, max_columns)
    qualified = dialect.qualified_identifier(table.schema_name, table.table_name)
    row_count = _row_count(conn, qualified)
    columns = [column.column_name for column in table.columns]

    distinct_x = {
        name: int(
            conn.execute(
                f"SELECT COUNT(DISTINCT {dialect.quote_identifier(name)}) FROM {qualified}"
            ).fetchone()[0]
        )
        for name in columns
    }

    fds: list[FunctionalDependency] = []
    for determinant in columns:
        quoted_x = dialect.quote_identifier(determinant)
        for dependent in columns:
            if dependent == determinant:
                continue
            quoted_y = dialect.quote_identifier(dependent)
            distinct_pairs = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM (SELECT DISTINCT {quoted_x}, {quoted_y} "
                    f"FROM {qualified})"
                ).fetchone()[0]
            )
            fds.append(
                FunctionalDependency(
                    determinant=(determinant,),
                    dependent=(dependent,),
                    violations=distinct_pairs - distinct_x[determinant],
                    row_count=row_count,
                )
            )
    return fds
