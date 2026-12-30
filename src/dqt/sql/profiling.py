"""
SQL profiling for DQT.

Computes, per table:

- The row count.
- Per column: NULL count, minimum, maximum, mean, and distinct count.

Query cost, stated plainly. **One aggregate query per table**, whatever the
column count and whatever the statistics asked for. A hundred-column table
producing five statistics each is one ``SELECT`` carrying roughly five
hundred aggregate expressions over a single scan -- not five hundred scans,
which is what the arithmetic looks like if each statistic fetches itself.
`AGENTS.md` "Performance rules" requires this, and
``tests/unit/sql/test_column_statistics.py`` counts the statements SQLite
actually executes, because a per-column implementation returns identical
numbers and only the clock would tell.

Two statistics are conditional, for different reasons:

- ``MIN``/``MAX``/``AVG`` are asked for only where the column's type
  supports them, and the **dialect** decides that. ``AVG`` over text is not
  a harmless no-op -- PostgreSQL raises, SQLite silently answers ``0.0`` --
  and a reported mean of zero cannot be told from a column that genuinely
  averages zero. The dialect also decides *how* to average
  (:meth:`~dqt.sql.dialects.base.Dialect.mean_expression`): a bare
  ``AVG(col)`` truncates and can overflow over an integer column on SQL
  Server, and PostgreSQL has no ``AVG`` at all over ``money``.
- ``COUNT(DISTINCT ...)`` holds every distinct value it sees, so it is the
  one statistic that can cost real memory server-side. It is on by default
  and can be declined through :class:`~dqt.common.models.ProfilingConfig`.
  It is also skipped for a type the dialect reports as unable to compare
  for equality at all (PostgreSQL's ``json`` and its geometric types; SQL
  Server's ``text``/``ntext``/``image``/``xml``/``geography``/``geometry``)
  -- see :meth:`~dqt.sql.dialects.base.Dialect.supports_distinct`. A text
  column's distinct count is taken byte-exact
  (:meth:`~dqt.sql.dialects.base.Dialect.exact_text_expression`)
  regardless of the column's own collation, so a case-insensitive
  collation cannot make two differently-spelt values look like one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from dqt.common.models import ConnectionConfig, DQMetric, ProfilingConfig, SamplingConfig
from dqt.sql._connect import get_connection, get_dialect_for
from dqt.sql.dependencies import (
    FunctionalDependency,
    UniqueColumnCombination,
    discover_functional_dependencies,
    discover_unique_column_combinations,
)
from dqt.sql.dialects import Dialect
from dqt.sql.schema_discovery import DiscoveredTable

# Bound on how many bytes of a binary min/max value are rendered into
# metadata (`NEW-AF`). A profiled bound is shown to a DBA, not analysed by a
# program, so a truncated preview of a long BLOB's leading bytes is exactly
# as useful as the whole thing and does not bloat a stored run with an
# arbitrarily large value.
_BINARY_METADATA_PREVIEW_BYTES = 32


def _json_safe_metadata_value(value: Any) -> Any:
    """Turn a raw driver value into one :func:`json.dumps` can serialize.

    ``ColumnProfile.min_value``/``max_value`` carry whatever the DBAPI driver
    returned for ``MIN``/``MAX``: a :class:`decimal.Decimal` for
    ``numeric``/``money`` on ``psycopg`` and ``pyodbc``, a
    :class:`datetime.date`/:class:`~datetime.datetime`/:class:`~datetime.time`
    for a temporal column, raw ``bytes`` for a binary one, or a
    :class:`uuid.UUID` for ``uuid``/``uniqueidentifier``. None of those are
    JSON-native, and :func:`dqt.common.storage.RunStore.save_run` used to
    call :func:`json.dumps` on them with no ``default``, so a run over any
    such column raised ``TypeError`` after every other stage had already
    completed -- nothing was stored, and no report was written (`NEW-AF`).

    This is applied only when metric metadata is built. The public
    :class:`ColumnProfile` itself is unchanged and still carries the raw
    driver value.

    Args:
        value: A profiled minimum or maximum, or ``None``.

    Returns:
        *value* unchanged when it is already ``None``, ``bool``, ``int``,
        ``float`` or ``str``. A :class:`~decimal.Decimal` becomes
        ``str(value)``, preserving its exact decimal digits rather than
        ``float``'s binary rounding. A date, datetime or time becomes its
        ISO-8601 ``isoformat()``. ``bytes``/``bytearray``/``memoryview``
        become ``"0x"`` followed by the hex of at most the first 32 bytes,
        with a trailing ``"…"`` when the value was longer than that.
        Anything else, including a :class:`uuid.UUID`, becomes ``str(value)``.

    Example:
        assert _json_safe_metadata_value(Decimal("12.50")) == "12.50"
        assert _json_safe_metadata_value(date(2024, 1, 2)) == "2024-01-02"
        assert _json_safe_metadata_value(b"\\x00\\xff") == "0x00ff"
    """
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date | datetime | time):
        return value.isoformat()
    if isinstance(value, bytes | bytearray | memoryview):
        raw = bytes(value)
        preview = "0x" + raw[:_BINARY_METADATA_PREVIEW_BYTES].hex()
        if len(raw) > _BINARY_METADATA_PREVIEW_BYTES:
            preview += "…"
        return preview
    return str(value)


@dataclass(slots=True)
class ColumnProfile:
    """Minimal profile for one column.

    Attributes:
        schema_name: Schema name.
        table_name: Table name.
        column_name: Column name.
        null_count: Number of NULL values in the column.
        row_count: Number of rows in the table.
        data_type: The column's declared database type, carried through from
            schema discovery. Consumers report this as the column's type; the
            profiler's own class name is not it.
        min_value: Smallest value present, or ``None`` when the column holds
            no values or its type does not order.
        max_value: Largest value present, on the same terms.
        mean_value: Arithmetic mean of the non-NULL values, or ``None`` for
            any type the engine cannot genuinely average. Absent rather than
            zero: SQLite answers ``AVG`` over text with ``0.0``, and a
            reported zero cannot be told from a column that averages zero.
        distinct_count: Number of distinct non-NULL values, or ``None`` when
            distinct counting was declined. ``None`` and ``0`` are different
            answers -- the second is what an all-NULL column genuinely has.
        normalized_distinct_count: Distinct values after folding case and
            surrounding whitespace, or ``None`` for a column the question was
            not asked of. Smaller than *distinct_count* means the same value
            is written more than one way -- a consistency finding rather than
            a uniqueness one.
        distinct_is_approximate: Whether *distinct_count* is an estimate.
            Set from what the engine actually did, not from what was asked
            for, so a request an engine cannot honour reads as exact.
        zero_count: Count of ``0`` values (numeric columns; parity DQT-11),
            or ``None`` for a type that does not suit it.
        negative_count: Count of values below zero (numeric columns).
        stddev_value: Standard deviation (numeric columns), or ``None``.
            PostgreSQL and SQL Server give a **sample** deviation; SQLite
            has no genuine one and reports ``None`` rather than passing a
            population figure off as the same statistic.
        empty_string_count: Count of ``''`` values (text columns).
        min_length: Shortest value's character count (text columns).
        max_length: Longest value's character count (text columns).
        format_patterns: The most common character-class masks of a text
            column's sampled values (parity DQT-11), each
            ``{"pattern": mask, "count": n}``, or ``None`` when
            ``extract_patterns`` is off or the column is not text. The
            Persian-vs-ASCII digit split is visible here: ``۹۹۹۹`` and
            ``9999`` are different masks.

    Example:
        profile = ColumnProfile(
            schema_name="main",
            table_name="customers",
            column_name="email",
            null_count=10,
            row_count=100,
        )
    """

    schema_name: str
    table_name: str
    column_name: str
    null_count: int
    row_count: int
    data_type: str = ""
    min_value: Any = None
    max_value: Any = None
    mean_value: float | None = None
    distinct_count: int | None = None
    normalized_distinct_count: int | None = None
    distinct_is_approximate: bool = False
    # Parity DQT-11: type-gated counters, computed in the same single
    # aggregate SELECT. Each is None for a column its type does not suit
    # (or an empty table, where the aggregate is NULL) -- absent, not zero.
    zero_count: int | None = None
    negative_count: int | None = None
    stddev_value: float | None = None
    empty_string_count: int | None = None
    min_length: int | None = None
    max_length: int | None = None
    # Parity DQT-11: opt-in format-pattern mining (extract_patterns). None
    # unless the column is text and mining ran.
    format_patterns: list[dict[str, Any]] | None = None


@dataclass(slots=True)
class TableProfile:
    """Minimal profile for one table.

    Attributes:
        schema_name: Schema name.
        table_name: Table name.
        row_count: Number of rows read. **The sample's size when *sampling*
            is set**, not the table's -- which is why the next attribute is
            not optional decoration.
        columns: Column-level profiles for the table.
        sampling: How the sample was taken, or None when every row was read.
            Absent rather than a falsy placeholder, so that a profile stored
            before sampling existed reads correctly as unsampled.
        unique_column_combinations: Discovered unique column combinations
            (parity DQT-12), empty unless ``discover_dependencies`` ran.
        functional_dependencies: Discovered ``X -> Y`` dependencies with their
            g1 violation counts, empty unless ``discover_dependencies`` ran.

    Example:
        profile = TableProfile(
            schema_name="main",
            table_name="customers",
            row_count=100,
            columns=[],
        )
    """

    schema_name: str
    table_name: str
    row_count: int
    columns: list[ColumnProfile]
    sampling: dict[str, object] | None = None
    # Parity DQT-12: discovered keys/dependencies, empty unless
    # ProfilingConfig.discover_dependencies ran for this table.
    unique_column_combinations: list[UniqueColumnCombination] = field(default_factory=list)
    functional_dependencies: list[FunctionalDependency] = field(default_factory=list)


#: How many values a text column samples when format-pattern mining runs
#: (parity DQT-11). Bounded so the opt-in cost stays flat no matter how wide
#: the table is; ``extract_patterns`` is off by default, so this never runs
#: unless asked.
_PATTERN_SAMPLE_LIMIT = 1000

#: How many of the most common masks a column's profile keeps.
_PATTERN_TOP_N = 5


def _char_class(ch: str) -> str:
    """One character's format class (parity DQT-11).

    An ASCII letter becomes ``A``, an ASCII digit ``9``, a
    Persian/Arabic-Indic digit ``۹`` (U+06F9), a Persian/Arabic
    letter ``ف`` (U+0641); whitespace and punctuation are returned
    unchanged. Digits are tested before letters because the Arabic block
    holds both, and a digit misread as a letter would collapse the very
    distinction this exists to surface.

    Args:
        ch: A single character.

    Returns:
        The character's class marker, or the character itself.

    Example:
        assert _char_class("۹") == "۹"
    """
    if ch.isspace():
        return ch
    if "a" <= ch <= "z" or "A" <= ch <= "Z":
        return "A"
    if "0" <= ch <= "9":
        return "9"
    # Arabic-Indic (U+0660-U+0669) and Extended Arabic-Indic / Persian
    # (U+06F0-U+06F9) digits, before the wider Arabic letter block.
    if "\u0660" <= ch <= "\u0669" or "\u06f0" <= ch <= "\u06f9":
        return "\u06f9"
    # The Arabic block (covers the Persian پ چ ژ گ) and Arabic Supplement.
    if "\u0600" <= ch <= "\u06ff" or "\u0750" <= ch <= "\u077f":
        return "\u0641"
    return ch


def _format_mask(value: str) -> str:
    """Map one string to its fixed-width character-class format mask.

    Each character becomes its class (see :func:`_char_class`), so the
    structure survives: a Persian date reads ``۹۹۹۹/۹۹/۹۹`` and a code
    ``AAA-9999``. The ASCII-vs-Persian digit split (``9`` vs ``۹``) is the
    point — a column mixing the two encodings yields two masks, turning the
    mixed-encoding bug common in Iranian databases into a visual finding.

    Args:
        value: One sampled string value.

    Returns:
        The fixed-width character-class mask.

    Example:
        assert _format_mask("abc-1234") == "AAA-9999"
    """
    return "".join(_char_class(ch) for ch in value)


def _read_count(row: Any, position: int | None) -> int | None:
    """Read one optional integer aggregate from the shared row, NULL-safe.

    An aggregate over no rows is NULL -- SQLite's ``SUM``/``MIN``/``MAX``
    over an empty set answer ``NULL``, not zero -- and a statistic the
    column's type does not suit has no position at all. Both read as
    ``None`` rather than a misleading zero (parity DQT-11).

    Args:
        row: The single row the aggregate query returned.
        position: The statistic's position, or None when not asked for.

    Returns:
        The integer value, or ``None``.

    Example:
        assert _read_count((5, None), 0) == 5
    """
    if position is None or row[position] is None:
        return None
    return int(row[position])


@dataclass(slots=True)
class _ColumnPlan:
    """Where one column's statistics sit in the shared aggregate row.

    Every column contributes a variable number of expressions to a single
    ``SELECT`` -- a text column has no mean, a declined distinct count has no
    slot -- so the mapping from column to result position cannot be computed
    from the column's index. It is recorded while the query is built and read
    back afterwards.

    Attributes:
        column: The discovered column this plan describes.
        non_null: Position of its ``COUNT(col)``.
        minimum: Position of its ``MIN``, or None when the type does not order.
        maximum: Position of its ``MAX``, or None on the same terms.
        mean: Position of its ``AVG``, or None when the type is not numeric.
        distinct: Position of its distinct count, or None when declined.
        normalized_distinct: Position of its case- and space-folded distinct
            count, or None for a column the question does not suit.
        distinct_is_approximate: Whether the distinct expression was the
            dialect's estimator. Recorded from what was *built*, not what was
            asked for.

    Example:
        plan = _ColumnPlan(column, non_null=1)
    """

    column: Any
    non_null: int
    minimum: int | None = None
    maximum: int | None = None
    mean: int | None = None
    distinct: int | None = None
    normalized_distinct: int | None = None
    distinct_is_approximate: bool = False
    # Parity DQT-11: positions of the type-gated counters, each None when
    # the column's type does not suit it (so it was never appended).
    zero_count: int | None = None
    negative_count: int | None = None
    stddev: int | None = None
    empty_string_count: int | None = None
    min_length: int | None = None
    max_length: int | None = None

    def read(self, row: Any, row_count: int) -> ColumnProfile:
        """Build this column's profile from the shared aggregate row.

        Args:
            row: The single row the aggregate query returned.
            row_count: ``COUNT(*)`` for the table or sample.

        Returns:
            The column's :class:`ColumnProfile`.

        Example:
            profile = plan.read(row, row_count)
        """
        mean = None if self.mean is None or row[self.mean] is None else float(row[self.mean])
        distinct = None if self.distinct is None else int(row[self.distinct])
        folded = None if self.normalized_distinct is None else int(row[self.normalized_distinct])
        return ColumnProfile(
            schema_name=self.column.schema_name,
            table_name=self.column.table_name,
            column_name=self.column.column_name,
            null_count=row_count - int(row[self.non_null]),
            row_count=row_count,
            data_type=self.column.data_type,
            min_value=None if self.minimum is None else row[self.minimum],
            max_value=None if self.maximum is None else row[self.maximum],
            mean_value=mean,
            distinct_count=distinct,
            normalized_distinct_count=folded,
            distinct_is_approximate=self.distinct_is_approximate,
            zero_count=_read_count(row, self.zero_count),
            negative_count=_read_count(row, self.negative_count),
            stddev_value=(
                None if self.stddev is None or row[self.stddev] is None else float(row[self.stddev])
            ),
            empty_string_count=_read_count(row, self.empty_string_count),
            min_length=_read_count(row, self.min_length),
            max_length=_read_count(row, self.max_length),
        )


class SqlProfiler:
    """Minimal SQL profiler for DQT.

    This profiler computes a basic profiling slice that is enough to feed the
    first pipeline shell: row counts, null counts, and completeness-oriented
    metrics.

    Args:
        connection_config: Validated connection settings.

    Example:
        profiler = SqlProfiler(connection_config)
        profiles = profiler.profile_tables(discovered_tables)
    """

    def __init__(
        self,
        connection_config: ConnectionConfig,
        sampling: SamplingConfig | None = None,
        profiling: ProfilingConfig | None = None,
    ) -> None:
        """Resolve the dialect once, for every table this profiler reads.

        The dialect is chosen from the DSN here rather than per query, so a
        profiler cannot end up quoting one table one way and the next
        another.

        Args:
            connection_config: Connection to profile through. May be
                read-only; profiling never writes.
            sampling: How to sample, or None to read every row.
            profiling: Which column statistics to compute, or None for the
                defaults.

        Example:
            profiler = SqlProfiler(ConnectionConfig(id="c", dsn="sqlite:///dev.db"))
        """
        self._connection_config = connection_config
        self._dialect: Dialect = get_dialect_for(connection_config)
        self._sampling = sampling
        self._profiling = profiling or ProfilingConfig()

    def profile_tables(self, tables: list[DiscoveredTable]) -> list[TableProfile]:
        """Profile discovered tables with simple aggregate queries.

        Args:
            tables: Tables discovered by schema discovery.

        Returns:
            A list of table profiles.

        Example:
            profiles = profiler.profile_tables(tables)
        """
        conn = get_connection(self._connection_config)
        try:
            return [self._profile_table(conn, table) for table in tables]
        finally:
            conn.close()

    def build_metrics(self, profiles: list[TableProfile], run_id: str) -> list[DQMetric]:
        """Convert profiling results into DQMetric objects.

        Args:
            profiles: Table profiles from profiling.
            run_id: Pipeline run identifier.

        Returns:
            A flat list of DQMetric instances.

        Example:
            metrics = profiler.build_metrics(profiles, run_id="run-001")
        """
        metrics: list[DQMetric] = []
        for profile in profiles:
            metrics.append(
                DQMetric(
                    run_id=run_id,
                    metric_name="row_count",
                    score=1.0,
                    schema_name=profile.schema_name,
                    table_name=profile.table_name,
                    value=float(profile.row_count),
                    metadata={},
                )
            )
            for column in profile.columns:
                completeness = 1.0
                if column.row_count > 0:
                    completeness = 1.0 - (column.null_count / column.row_count)

                metrics.extend(self._quality_metrics(column, run_id))
                metrics.append(
                    DQMetric(
                        run_id=run_id,
                        dimension="completeness",
                        score=completeness,
                        schema_name=column.schema_name,
                        table_name=column.table_name,
                        column_name=column.column_name,
                        value=float(column.null_count),
                        metadata={
                            "null_count": column.null_count,
                            "row_count": column.row_count,
                            # None is carried through rather than defaulted.
                            # A text column has no mean, and a zero here
                            # could not be told from one that averages zero.
                            #
                            # Made JSON-safe here, not on ColumnProfile: the
                            # profile itself keeps the raw driver value, and
                            # only this stored/reported representation needs
                            # to survive json.dumps (`NEW-AF`).
                            "min_value": _json_safe_metadata_value(column.min_value),
                            "max_value": _json_safe_metadata_value(column.max_value),
                            "mean_value": column.mean_value,
                            "distinct_count": column.distinct_count,
                            "distinct_is_approximate": column.distinct_is_approximate,
                        },
                    )
                )
        return metrics

    def _plan_column(self, column: Any, expressions: list[str]) -> _ColumnPlan:
        """Append one column's aggregate expressions and record where they land.

        Appending into the caller's list is what keeps this a single query:
        every column's statistics join the same ``SELECT`` rather than
        earning one of their own.

        Which statistics are asked for depends on the column's type, and the
        dialect decides that. ``AVG`` over text is not a harmless no-op --
        PostgreSQL raises and SQLite answers ``0.0`` -- so an ungated
        profiler either crashes or reports a wrong mean. Distinct counting
        asks two further, separate questions of the dialect: whether the
        type can be compared for equality at all
        (:meth:`~dqt.sql.dialects.base.Dialect.supports_distinct`), and
        whether it stores text
        (:meth:`~dqt.sql.dialects.base.Dialect.is_text_type`) and so needs a
        second, case/space-folded count to detect inconsistent spellings.

        Args:
            column: The discovered column to profile.
            expressions: The aggregate list being built, appended to in place.

        Returns:
            The :class:`_ColumnPlan` recording each statistic's position.

        Example:
            plan = profiler._plan_column(column, expressions)
        """
        quoted = self._dialect.quote_identifier(column.column_name)
        plan = _ColumnPlan(column=column, non_null=len(expressions))
        expressions.append(f"COUNT({quoted})")

        if self._dialect.supports_min_max(column.data_type):
            plan.minimum = len(expressions)
            expressions.append(f"MIN({quoted})")
            plan.maximum = len(expressions)
            expressions.append(f"MAX({quoted})")

        if self._dialect.supports_mean(column.data_type):
            plan.mean = len(expressions)
            expressions.append(self._dialect.mean_expression(quoted, column.data_type))
            # Parity DQT-11: the numeric counters and the dialect's stddev
            # ride this same single SELECT -- expressions, not queries, so
            # the single-pass invariant holds. The column is read through
            # numeric_value_sql, so a type needing a cast (PostgreSQL's money
            # -- no STDDEV_SAMP and no `= 0` operator) is cast to a numeric
            # first. SQLite's stddev_sql is None (no genuine stddev), so no
            # expression is appended there.
            numeric = self._dialect.numeric_value_sql(quoted, column.data_type)
            plan.zero_count = len(expressions)
            expressions.append(f"SUM(CASE WHEN {numeric} = 0 THEN 1 ELSE 0 END)")
            plan.negative_count = len(expressions)
            expressions.append(f"SUM(CASE WHEN {numeric} < 0 THEN 1 ELSE 0 END)")
            stddev = self._dialect.stddev_sql(numeric)
            if stddev is not None:
                plan.stddev = len(expressions)
                expressions.append(stddev)

        if self._dialect.is_text_type(column.data_type):
            # Parity DQT-11: the text counters and the character-length
            # bounds, in the same single SELECT. char_length_sql carries
            # each engine's honest character count (DQT-03).
            plan.empty_string_count = len(expressions)
            expressions.append(f"SUM(CASE WHEN {quoted} = '' THEN 1 ELSE 0 END)")
            length = self._dialect.char_length_sql(quoted)
            plan.min_length = len(expressions)
            expressions.append(f"MIN({length})")
            plan.max_length = len(expressions)
            expressions.append(f"MAX({length})")

        # Distinct counting asks a question of its own: some types cannot be
        # compared for equality at all (PostgreSQL's json, geometric types;
        # SQL Server's text/ntext/image/xml/geography/geometry), and a
        # column the engine refuses to compare is skipped rather than
        # crashing the table's one aggregate query.
        if self._profiling.distinct_counts and self._dialect.supports_distinct(column.data_type):
            estimated = None
            if self._profiling.approximate_distinct:
                estimated = self._dialect.approximate_distinct_expression(quoted)
            # Set from the expression that was actually built. Setting it from
            # the request would report an exact count as an estimate on every
            # engine that has no estimator to offer.
            plan.distinct_is_approximate = estimated is not None
            plan.distinct = len(expressions)
            is_text = self._dialect.is_text_type(column.data_type)
            if estimated:
                expressions.append(estimated)
            elif is_text:
                # A byte-exact comparison, regardless of the column's own
                # collation -- a case-insensitive one would otherwise make
                # this equal the folded count below and hide every spelling
                # variant that differs only by case (`NEW-AF`).
                expressions.append(f"COUNT(DISTINCT {self._dialect.exact_text_expression(quoted)})")
            else:
                expressions.append(f"COUNT(DISTINCT {quoted})")

            # Only where the answer can differ. Case-folding a number is
            # meaningless work in the hot query, and an estimate cannot be
            # compared against an exact count to decide anything.
            if not estimated and is_text:
                folded = self._dialect.normalized_text_expression(quoted)
                plan.normalized_distinct = len(expressions)
                expressions.append(f"COUNT(DISTINCT {folded})")

        return plan

    def _quality_metrics(self, column: ColumnProfile, run_id: str) -> list[DQMetric]:
        """Score uniqueness and consistency for one column.

        Produced **whether or not anything is wrong**. A dimension with no
        metric renders as "not measured", which is indistinguishable from
        measured-and-fine -- the distinction `F2` made load-bearing for
        referential integrity, and the same argument applies here.

        A column the statistic was not computed for is skipped rather than
        scored 1.0, because that would claim a check nobody ran.

        Args:
            column: One profiled column.
            run_id: The current run.

        Returns:
            Zero, one or two metrics.

        Example:
            metrics = profiler._quality_metrics(column, "run-1")
        """
        metrics: list[DQMetric] = []
        present = column.row_count - column.null_count

        if column.distinct_count is not None and not column.distinct_is_approximate:
            # The share of non-NULL values that are their own value. An empty
            # column is vacuously unique rather than a division by zero.
            score = 1.0 if present == 0 else column.distinct_count / present
            metrics.append(
                DQMetric(
                    run_id=run_id,
                    dimension="uniqueness",
                    score=min(score, 1.0),
                    schema_name=column.schema_name,
                    table_name=column.table_name,
                    column_name=column.column_name,
                    value=float(present - column.distinct_count),
                    metadata={
                        "distinct_count": column.distinct_count,
                        "non_null_count": present,
                    },
                )
            )

        if column.distinct_count is not None and column.normalized_distinct_count is not None:
            # The share of spellings that survive folding. All of them
            # surviving means every value is written one way.
            score = (
                1.0
                if column.distinct_count == 0
                else column.normalized_distinct_count / column.distinct_count
            )
            metrics.append(
                DQMetric(
                    run_id=run_id,
                    dimension="consistency",
                    score=min(score, 1.0),
                    schema_name=column.schema_name,
                    table_name=column.table_name,
                    column_name=column.column_name,
                    value=float(column.distinct_count - column.normalized_distinct_count),
                    metadata={
                        "distinct_count": column.distinct_count,
                        "normalized_distinct_count": column.normalized_distinct_count,
                    },
                )
            )
        return metrics

    def _profile_table(self, conn: Any, table: DiscoveredTable) -> TableProfile:
        """Profile one table with a single aggregate query.

        The row count and every column's NULL count come back from one scan.
        This used to be one query per column plus a row count, so a
        hundred-column table cost a hundred and one full scans to produce what
        one pass can.

        ``COUNT(*)`` counts rows and ``COUNT(col)`` counts non-NULL values, so
        the NULL count is their difference -- no per-column predicate, and no
        second look at the table.

        Args:
            conn: Open connection to the profiled database.
            table: The table to profile.

        Returns:
            Its :class:`TableProfile`.

        Example:
            profile = profiler._profile_table(conn, table)
        """
        table_ref = self._dialect.qualified_identifier(table.schema_name, table.table_name)
        expressions = ["COUNT(*)"]
        plans = [self._plan_column(column, expressions) for column in table.columns]
        # The sample is substituted where the table name goes, so the same
        # single aggregate query runs over it. One pass either way -- what
        # changes is how many rows that pass reads.
        read_from = table_ref
        sampling: dict[str, object] | None = None
        if self._sampling is not None:
            read_from = self._dialect.sampled_table_expression(
                table_ref,
                self._sampling.strategy,
                self._sampling.limit,
                self._sampling.seed,
            )
            sampling = {
                "strategy": self._sampling.strategy,
                "limit": self._sampling.limit,
            }

        statement = self._dialect.select_aggregates_sql(read_from, expressions)
        row = conn.execute(statement).fetchone()

        # An aggregate over an empty table returns one row of zeros rather
        # than no rows; reading it as "no result" would make row_count wrong.
        row_count = int(row[0])
        columns = [plan.read(row, row_count) for plan in plans]
        # Parity DQT-11: opt-in format-pattern mining. Only when asked does
        # this add statements — the contract's hard invariant is that
        # extract_patterns off costs zero extra queries per table.
        if self._profiling.extract_patterns:
            self._mine_patterns(conn, table, columns)
        # Parity DQT-12: opt-in dependency discovery. A table over the column
        # cap is skipped (not raised) so one wide table never breaks the whole
        # profile; the discovery functions still refuse it for a direct caller.
        uccs: list[UniqueColumnCombination] = []
        fds: list[FunctionalDependency] = []
        if (
            self._profiling.discover_dependencies
            and len(table.columns) <= self._profiling.max_fd_columns
        ):
            uccs = discover_unique_column_combinations(
                conn, table, self._dialect, max_columns=self._profiling.max_fd_columns
            )
            fds = discover_functional_dependencies(
                conn, table, self._dialect, max_columns=self._profiling.max_fd_columns
            )
        return TableProfile(
            schema_name=table.schema_name,
            table_name=table.table_name,
            row_count=row_count,
            columns=columns,
            sampling=sampling,
            unique_column_combinations=uccs,
            functional_dependencies=fds,
        )

    def _mine_patterns(
        self, conn: Any, table: DiscoveredTable, columns: list[ColumnProfile]
    ) -> None:
        """Attach character-class format masks to the table's text columns.

        Parity DQT-11. Called only when ``extract_patterns`` is on, so the
        default profile costs no extra statement. Each text column gets one
        bounded sample of its non-NULL values; every value becomes a
        fixed-width character-class mask, and the most common
        ``_PATTERN_TOP_N`` ride on the column's profile. The ASCII-vs-Persian
        digit split (``9`` vs ``۹``) is preserved, so a column
        mixing the two encodings shows two masks instead of one.

        Args:
            conn: Open connection to the profiled database.
            table: The table being profiled.
            columns: The column profiles, mutated in place.

        Example:
            profiler._mine_patterns(conn, table, columns)
        """
        table_ref = self._dialect.qualified_identifier(table.schema_name, table.table_name)
        for column, profile in zip(table.columns, columns, strict=True):
            if not self._dialect.is_text_type(column.data_type):
                continue
            quoted = self._dialect.quote_identifier(column.column_name)
            statement = self._dialect.limited_select_sql(
                table_ref,
                [quoted],
                where_clause=f"{quoted} IS NOT NULL",
                limit=_PATTERN_SAMPLE_LIMIT,
            )
            rows = conn.execute(statement).fetchall()
            counts: dict[str, int] = {}
            for row in rows:
                value = row[0]
                if isinstance(value, str):
                    mask = _format_mask(value)
                    counts[mask] = counts.get(mask, 0) + 1
            top = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:_PATTERN_TOP_N]
            profile.format_patterns = [{"pattern": mask, "count": count} for mask, count in top]
