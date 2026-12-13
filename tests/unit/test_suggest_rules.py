"""suggest-rules: candidate rule generation from a profile (Phase 1.4).

The tests mirror the module's three layers:

1. **Pure derivation** (``_derive``) — what a column's profile suggests
   before any values are fetched. No database, no connection: every branch
   of the suggestion logic is testable here, including the boundaries
   (enum minimum/maximum, unique-vs-enum conflict avoidance, numeric
   bounds coercion).
2. **The orchestrator** (``suggest_rules``) — the same logic against a
   seeded SQLite database, where the enum fetch happens. The boundaries
   that need real values are tested here: string enums are suggested with
   their values; numeric and float enums are skipped (the coercion of a
   stringified reference list is engine-dependent — verified on SQLite via
   column affinity, unverified on PostgreSQL/SQL Server — so v1 proposes
   them nowhere); a unique column never becomes an enum.
3. **The contract that matters** — the emitted file must *load*: every
   suggestion round-trips through ``load_rules`` as a valid ``RuleConfig``,
   names are unique, severities are the advisory default. A suggestion a
   reviewer cannot load is a suggestion they cannot review.

The CLI end-to-end runs ``dqt suggest-rules`` through ``main()`` and checks
both output modes (file and stdout).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from dqt.common.config_loader import load_rules
from dqt.common.models import ConnectionConfig, RuleConfig
from dqt.sql.profiling import ColumnProfile
from dqt.sql.schema_discovery import discover_schema
from dqt.suggest import ENUM_MAX_VALUES, _derive, suggest_rules

KNOWN_EXPRESSIONS = {
    "NOT NULL",
    "UNIQUE",
    "RANGE",
    "REGEX",
    "REFERENCE",
    "UNIQUE_TOGETHER",
    "FOREIGN_KEY",
    "CONDITIONAL_NOT_NULL",
    "ROW_COUNT_MATCH",
    "AGGREGATE_MATCH",
    "FRESHNESS",
    "ROW_COUNT",
    "SCHEMA_MATCH",
}


def _profile(
    *,
    rows: int,
    nulls: int = 0,
    distinct: int | None = None,
    minimum: Any = None,
    maximum: Any = None,
    mean: Any = None,
    data_type: str = "INTEGER",
) -> ColumnProfile:
    """Build a ColumnProfile for the pure-derivation tests.

    Args:
        rows: The table's row count.
        nulls: NULL count in the column.
        distinct: Distinct non-NULL count, or None when not computed.
        minimum: The observed minimum, if any.
        maximum: The observed maximum, if any.
        mean: The observed mean, if any — its presence is the numeric gate.
        data_type: The declared type string.

    Returns:
        The profile.

    Example:
        profile = _profile(rows=10, distinct=3, data_type="TEXT")
    """
    return ColumnProfile(
        schema_name="main",
        table_name="t",
        column_name="c",
        null_count=nulls,
        row_count=rows,
        data_type=data_type,
        min_value=minimum,
        max_value=maximum,
        mean_value=mean,
        distinct_count=distinct,
    )


class TestPureDerivation:
    """Every branch of the suggestion logic, without a database."""

    def test_an_empty_table_suggests_nothing(self) -> None:
        rules, candidate = _derive(_profile(rows=0), max_enum_values=20)
        assert rules == []
        assert candidate is False

    def test_a_complete_column_suggests_not_null(self) -> None:
        rules, _ = _derive(_profile(rows=10, distinct=4), max_enum_values=20)
        assert [r["expression"] for r in rules] == ["NOT NULL"]
        assert rules[0]["dimension"] == "completeness"

    def test_a_nullable_column_gets_no_not_null(self) -> None:
        rules, _ = _derive(_profile(rows=10, nulls=2, distinct=4), max_enum_values=20)
        assert rules == []

    def test_a_unique_column_suggests_unique_and_is_not_an_enum(self) -> None:
        """The conflict-avoidance rule: a column whose values are all
        distinct is a key, and an enum listing every value would be a
        constraint that flags nothing while looking like one."""
        rules, candidate = _derive(_profile(rows=5, distinct=5), max_enum_values=20)
        assert [r["expression"] for r in rules] == ["NOT NULL", "UNIQUE"]
        assert candidate is False

    def test_a_numeric_column_suggests_range_with_observed_bounds(self) -> None:
        rules, _ = _derive(
            _profile(rows=10, distinct=8, minimum=1.5, maximum=9.5, mean=5.0),
            max_enum_values=20,
        )
        range_rule = next(r for r in rules if r["expression"] == "RANGE")
        assert range_rule["params"] == {"min": 1.5, "max": 9.5}
        assert range_rule["dimension"] == "validity"

    def test_decimal_bounds_become_floats(self) -> None:
        """A Decimal bound is emitted as a float: the file is JSON, and the
        reviewer sees a number they can widen. Exact money ranges are the
        reviewer's call, not the suggestion's."""
        rules, _ = _derive(
            _profile(
                rows=10, distinct=8, minimum=Decimal("10.55"), maximum=Decimal("20.45"), mean=15.0
            ),
            max_enum_values=20,
        )
        range_rule = next(r for r in rules if r["expression"] == "RANGE")
        assert range_rule["params"] == {"min": 10.55, "max": 20.45}

    def test_bool_bounds_are_refused(self) -> None:
        """True is not a quantity; a RANGE over it would be a typo made
        visible as a constraint."""
        rules, _ = _derive(
            _profile(rows=10, distinct=8, minimum=True, maximum=False, mean=0.5),
            max_enum_values=20,
        )
        assert all(r["expression"] != "RANGE" for r in rules)

    def test_a_text_column_gets_no_range(self) -> None:
        """The mean is the numeric gate: a column the engine cannot
        average is not a column whose min/max bound a RANGE."""
        rules, _ = _derive(
            _profile(rows=10, distinct=8, minimum="a", maximum="z", mean=None, data_type="TEXT"),
            max_enum_values=20,
        )
        assert all(r["expression"] != "RANGE" for r in rules)

    @pytest.mark.parametrize(
        ("distinct", "rows", "candidate"),
        [
            (1, 100, False),  # a one-value column is not an enum
            (2, 100, True),  # the minimum enum
            (20, 100, True),  # the maximum enum
            (21, 100, False),  # past the cap
            (3, 3, False),  # distinct == rows: a key, not an enum
            (None, 100, False),  # distinct never computed
        ],
    )
    def test_enum_candidate_boundaries(
        self, distinct: int | None, rows: int, candidate: bool
    ) -> None:
        _, flag = _derive(_profile(rows=rows, distinct=distinct), max_enum_values=20)
        assert flag is candidate

    def test_rule_names_have_no_spaces(self) -> None:
        """RuleConfig's name is a slug; a table name with spaces must not
        smuggle one in."""
        profile = ColumnProfile(
            schema_name="main",
            table_name="order lines",
            column_name="line no",
            null_count=0,
            row_count=10,
            distinct_count=4,
        )
        rules, _ = _derive(profile, max_enum_values=20)
        assert rules
        for rule in rules:
            assert " " not in rule["name"]

    def test_every_suggestion_carries_the_advisory_severity(self) -> None:
        rules, _ = _derive(
            _profile(rows=10, distinct=3, minimum=1, maximum=9, mean=5.0),
            max_enum_values=20,
        )
        assert rules
        assert all(r["severity"] == "warning" for r in rules)


SEED = """
    CREATE TABLE statuses (id INTEGER PRIMARY KEY, status TEXT);
    INSERT INTO statuses (id, status) VALUES
        (1,'OPEN'),(2,'CLOSED'),(3,'PENDING'),(4,'OPEN'),(5,'CLOSED'),
        (6,'PENDING'),(7,'OPEN'),(8,'CLOSED'),(9,'PENDING'),(10,'OPEN');
    CREATE TABLE codes (id INTEGER PRIMARY KEY, code INTEGER);
    INSERT INTO codes VALUES (1,10),(2,20),(3,30),(4,40),(5,50);
    CREATE TABLE levels (id INTEGER PRIMARY KEY, level INTEGER);
    INSERT INTO levels VALUES (1,1),(2,2),(3,1),(4,2);
    CREATE TABLE prices (id INTEGER PRIMARY KEY, amount REAL);
    INSERT INTO prices VALUES (1,10.5),(2,20.25),(3,30.0),(4,10.5);
    CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT);
    INSERT INTO notes VALUES (1,'a'),(2,'b'),(3,'c'),(4,NULL);
"""


def _run(make_sqlite_db: Callable[[str, str], Path], name: str) -> list[dict[str, Any]]:
    """Suggest rules for the seeded database.

    Args:
        make_sqlite_db: Factory fixture building a SQLite file.
        name: Distinct database filename.

    Returns:
        The suggestion dicts, in emission order.

    Example:
        suggestions = _run(make_sqlite_db, "s.db")
    """
    database = make_sqlite_db(name, SEED)
    config = ConnectionConfig(id="s", dsn=f"sqlite:///{database}")
    return suggest_rules(config, discover_schema(config))


def _rules_for(
    suggestions: list[dict[str, Any]], table: str, column: str
) -> dict[str, dict[str, Any]]:
    """Index one column's suggestions by expression.

    Args:
        suggestions: The full suggestion list.
        table: The table to select.
        column: The column to select — tables here have more than one
            column, and expressions repeat across columns.

    Returns:
        Expression -> rule dict for that column.

    Example:
        by_expr = _rules_for(suggestions, "statuses", "status")
    """
    selected = [
        r
        for r in suggestions
        if r["scope"]["table_pattern"] == table and r["scope"]["column_pattern"] == column
    ]
    return {r["expression"]: r for r in selected}


class TestOrchestratorOnASeededDatabase:
    """The same logic with real values fetched for real."""

    def test_a_string_enum_suggests_reference_with_its_values(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        by_expr = _rules_for(_run(make_sqlite_db, "s_enum.db"), "statuses", "status")
        assert "REFERENCE" in by_expr
        assert set(by_expr["REFERENCE"]["params"]["values"]) == {
            "OPEN",
            "CLOSED",
            "PENDING",
        }
        assert "NOT NULL" in by_expr

    def test_a_unique_column_is_not_an_enum(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        by_expr = _rules_for(_run(make_sqlite_db, "s_unique.db"), "codes", "code")
        assert "UNIQUE" in by_expr
        assert "REFERENCE" not in by_expr

    def test_a_numeric_enum_is_not_suggested(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """The boundary, with real values: levels holds 1 and 2 — an enum
        by the profile's count, but the reference list would be strings
        compared against integers, and that coercion is engine-dependent.
        Skipped, not guessed."""
        by_expr = _rules_for(_run(make_sqlite_db, "s_numeric.db"), "levels", "level")
        assert "REFERENCE" not in by_expr
        assert "NOT NULL" in by_expr  # the other suggestions still land

    def test_a_float_enum_is_not_suggested(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        by_expr = _rules_for(_run(make_sqlite_db, "s_float.db"), "prices", "amount")
        assert "REFERENCE" not in by_expr
        range_rule = by_expr["RANGE"]
        assert range_rule["params"] == {"min": 10.5, "max": 30.0}

    def test_a_nullable_text_column_still_suggests_its_enum(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """NULLs are excluded from a REFERENCE check by the rule's own
        CASE, so nullability does not disqualify the suggestion — but
        NOT NULL must not be suggested for the same column."""
        by_expr = _rules_for(_run(make_sqlite_db, "s_notes.db"), "notes", "body")
        assert "REFERENCE" in by_expr
        assert set(by_expr["REFERENCE"]["params"]["values"]) == {"a", "b", "c"}
        assert "NOT NULL" not in by_expr


class TestTheFileLoads:
    """The contract that matters: a reviewer can load what is suggested."""

    def test_every_suggestion_round_trips_through_load_rules(
        self, make_sqlite_db: Callable[[str, str], Path], tmp_path: Path
    ) -> None:
        database = make_sqlite_db("s_round.db", SEED)
        config = ConnectionConfig(id="s", dsn=f"sqlite:///{database}")
        suggestions = suggest_rules(config, discover_schema(config))
        assert suggestions, "the seed is designed to produce suggestions"

        rules_file = tmp_path / "suggested.json"
        rules_file.write_text(json.dumps({"rules": suggestions}, indent=2), encoding="utf-8")

        loaded = load_rules(str(rules_file))
        assert loaded
        names = [rule.name for rule in loaded]
        assert len(names) == len(set(names)), "duplicate rule names"
        for rule in loaded:
            assert isinstance(rule, RuleConfig)
            assert rule.expression in KNOWN_EXPRESSIONS
            assert rule.severity == "warning"

    def test_the_enum_max_is_a_module_constant_not_a_magic_number(self) -> None:
        assert ENUM_MAX_VALUES == 20


class TestCliEndToEnd:
    """``dqt suggest-rules`` writes the file, or prints it, and exits 0."""

    def _argv(self, database: Path, *extra: str) -> list[str]:
        return ["dqt", "suggest-rules", "--dsn", f"sqlite:///{database}", *extra]

    def test_output_mode_writes_a_loadable_file(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from dqt import cli

        database = make_sqlite_db("s_cli_file.db", SEED)
        out_file = tmp_path / "suggested.json"

        original = sys.argv
        sys.argv = self._argv(database, "--output", str(out_file))
        try:
            with pytest.raises(SystemExit) as raised:
                cli.main()
        finally:
            sys.argv = original

        assert raised.value.code == 0
        payload = json.loads(out_file.read_text(encoding="utf-8"))
        assert payload["rules"]
        assert "REFERENCE" in json.dumps(payload)

    def test_stdout_mode_prints_the_payload(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from dqt import cli

        database = make_sqlite_db("s_cli_stdout.db", SEED)

        original = sys.argv
        sys.argv = self._argv(database)
        try:
            with pytest.raises(SystemExit) as raised:
                cli.main()
        finally:
            sys.argv = original

        assert raised.value.code == 0
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert payload["rules"]
