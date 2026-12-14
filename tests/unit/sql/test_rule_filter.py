"""The row filter: which rows a rule evaluates over (Phase 1.5b).

``RuleConfig.filter`` narrows a rule to a subset of rows — "check NOT NULL
on email, but only for active customers" — through a constrained predicate:
a column, a closed set of operators, and a bound value. It is deliberately
NOT raw SQL: the closed set is what keeps a rule file from becoming an
arbitrary-query escape hatch, the same reasoning the expression set rests
on.

The mechanics, stated so the tests below have a contract:

- A filtered rule compiles to a one-row-per-table derived table —
  ``(SELECT * FROM <table> WHERE <predicate>) AS "dqt_filtered"`` — and
  its aggregates run inside it. The shape is the reconciliation compiler's
  precedent: the check pays for its own scan, because a filtered rule's
  WHERE narrows rows and narrowing is never shareable with an unfiltered
  check. Two rules with the *same* filter share the derived table — the
  engine groups by identical from_clause *and* identical filter binds,
  because one placeholder in the shared FROM holds one value.
- Bare aggregates answer on an empty subset: a filter matching no rows
  makes every count zero, and zero violations pass. An empty filtered set
  is a verdict ("nothing to check"), not an error.
- Percent thresholds are of the *filtered* population — the COUNT(*) the
  aggregate sees is the subset's, which is what "warn at 1%" means for a
  rule that only looks at active rows.
- v1 scope: the four column-level count-based expressions (NOT NULL,
  UNIQUE, RANGE, REGEX). The table-level ones carry subquery/CASE shapes
  that need per-fragment filter integration, and REFERENCE compares
  through qualified references that a derived table does not carry —
  both are refused by name rather than silently ignored (NEW-Q again).

The model refuses the shapes that would make a filter meaningless: a
value on an ``is_null``/``is_not_null`` operator, a missing value on one
that needs it, an operator outside the closed set.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from dqt.common.models import ConnectionConfig, RuleConfig, RuleFilter, RuleScope
from dqt.sql.rules import apply_rules
from dqt.sql.schema_discovery import discover_schema

SEED = """
    CREATE TABLE orders (
        id INTEGER PRIMARY KEY,
        email TEXT,
        amount REAL,
        status TEXT
    );
    INSERT INTO orders (id, email, amount, status) VALUES
        (1, 'a@x.com', 10.0,  'active'),
        (2, NULL,      20.0,  'active'),
        (3, NULL,      NULL,  'inactive'),
        (4, 'b@x.com', 30.0,  'active'),
        (5, NULL,      50.0,  'inactive');
"""


def _rule(
    expression: str,
    params: dict[str, Any],
    *,
    table: str = "orders",
    column: str | None = None,
    dimension: str = "completeness",
    severity: str = "error",
    filter_spec: dict[str, Any] | None = None,
    thresholds: dict[str, Any] | None = None,
) -> RuleConfig:
    """Build one rule.

    Args:
        expression: The rule expression.
        params: Expression parameters.
        table: Target table pattern.
        column: Target column pattern.
        dimension: A closed-set dimension.
        severity: The rule's severity.
        filter_spec: The row filter, as a dict, or None.
        thresholds: The ladder, as a dict, or None.

    Returns:
        The rule.

    Example:
        rule = _rule("NOT NULL", {}, column="email",
                     filter_spec={"column": "status", "op": "equals",
                                  "value": "active"})
    """
    kwargs: dict[str, Any] = {
        "name": f"{expression.lower().replace(' ', '_')}_{column or table}",
        "dimension": dimension,
        "severity": severity,
        "scope": RuleScope(table_pattern=table, column_pattern=column),
        "expression": expression,
        "params": params,
    }
    if filter_spec is not None:
        kwargs["filter"] = filter_spec
    if thresholds is not None:
        kwargs["thresholds"] = thresholds
    return RuleConfig(**kwargs)


def _run(
    make_sqlite_db: Callable[[str, str], Path],
    name: str,
    rules: list[RuleConfig],
) -> tuple[list[Any], list[Any]]:
    """Evaluate rules against the seeded database.

    Args:
        make_sqlite_db: Factory fixture building a SQLite file.
        name: Distinct database filename.
        rules: The rules to evaluate.

    Returns:
        The issues and the per-rule summaries.

    Example:
        issues, runs = _run(make_sqlite_db, "t.db", [rule])
    """
    db_file = make_sqlite_db(name, SEED)
    config = ConnectionConfig(id="s", dsn=f"sqlite:///{db_file}")
    return apply_rules("run-1", config, rules, discover_schema(config))


ACTIVE = {"column": "status", "op": "equals", "value": "active"}


class TestTheFilterModel:
    """The shapes the config layer accepts or refuses."""

    def _filter(self, **overrides: Any) -> RuleFilter:
        base: dict[str, Any] = {"column": "status", "op": "equals", "value": "active"}
        base.update(overrides)
        return RuleFilter(**base)

    def test_a_scalar_predicate_parses(self) -> None:
        parsed = self._filter()
        assert parsed.column == "status"
        assert parsed.op == "equals"
        assert parsed.value == "active"

    @pytest.mark.parametrize(
        "op",
        [
            "equals",
            "not_equals",
            "is_null",
            "is_not_null",
            "greater_than",
            "greater_or_equal",
            "less_than",
            "less_or_equal",
        ],
    )
    def test_every_operator_in_the_closed_set_parses(self, op: str) -> None:
        needs_value = op not in ("is_null", "is_not_null")
        parsed = self._filter(op=op, **({"value": 1} if needs_value else {"value": None}))
        assert parsed.op == op

    def test_a_missing_value_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="value"):
            RuleFilter(column="status", op="equals")

    def test_a_value_on_a_null_operator_is_refused(self) -> None:
        """``is_null`` with a value says two things at once; refusing is
        cheaper than guessing which one the author meant."""
        with pytest.raises(ValidationError, match="value"):
            self._filter(op="is_null", value="active")

    def test_an_operator_outside_the_set_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            self._filter(op="like")

    def test_an_unknown_key_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            RuleFilter(column="status", op="equals", value="active", collate="nocase")  # type: ignore[call-arg]

    def test_the_rule_config_defaults_to_no_filter(self) -> None:
        rule = _rule("NOT NULL", {}, column="email")
        assert rule.filter is None


class TestTheFilteredVerdict:
    """The aggregates run inside the subset — hand-counted from the seed."""

    def test_only_the_subset_is_counted(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        """Rows 2, 3, 5 have NULL emails; the 'active' filter keeps only
        row 2 — one violation, not three."""
        issues, runs = _run(
            make_sqlite_db,
            "f_count.db",
            [_rule("NOT NULL", {}, column="email", filter_spec=ACTIVE)],
        )
        assert len(issues) == 1
        assert issues[0].evidence["null_count"] == 1
        assert runs[0].targets_checked == 1

    def test_without_the_filter_the_whole_table_is_counted(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """The control: the same rule unfiltered sees all three NULLs."""
        issues, _ = _run(
            make_sqlite_db,
            "f_control.db",
            [_rule("NOT NULL", {}, column="email")],
        )
        assert issues[0].evidence["null_count"] == 3

    def test_an_empty_subset_is_a_verdict_not_an_error(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """No row matches 'archived': the rule checked nothing and found
        nothing wrong — a bare aggregate answers on an empty set."""
        issues, runs = _run(
            make_sqlite_db,
            "f_empty.db",
            [
                _rule(
                    "NOT NULL",
                    {},
                    column="email",
                    filter_spec={"column": "status", "op": "equals", "value": "archived"},
                )
            ],
        )
        assert issues == []
        assert runs[0].targets_error == 0

    def test_the_other_operators_address_rows_by_their_own_meaning(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """id > 2 keeps rows 3, 4, 5; two of them have NULL emails."""
        issues, _ = _run(
            make_sqlite_db,
            "f_gt.db",
            [
                _rule(
                    "NOT NULL",
                    {},
                    column="email",
                    filter_spec={"column": "id", "op": "greater_than", "value": 2},
                )
            ],
        )
        assert issues[0].evidence["null_count"] == 2

    def test_is_not_null_filters_the_other_way(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """RANGE over amount, restricted to rows that have an email: rows
        1 and 4 (amounts 10 and 30, both inside [0, 100]) — no violation."""
        issues, _ = _run(
            make_sqlite_db,
            "f_isnotnull.db",
            [
                _rule(
                    "RANGE",
                    {"min": 0, "max": 100},
                    column="amount",
                    dimension="validity",
                    filter_spec={"column": "email", "op": "is_not_null"},
                )
            ],
        )
        assert issues == []

    def test_percent_thresholds_are_of_the_filtered_population(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """One NULL of the three active rows is 33%: under a fail bound of
        50% the filtered rule passes — the same bound unfiltered (3 of 5 =
        60%) would fail. The percent is of the subset the rule sees."""
        issues, _ = _run(
            make_sqlite_db,
            "f_pct.db",
            [
                _rule(
                    "NOT NULL",
                    {},
                    column="email",
                    filter_spec=ACTIVE,
                    thresholds={"fail_percent_at": 50},
                )
            ],
        )
        assert issues == []

    def test_a_threshold_that_only_the_filter_crosses_fires(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """fail_at=2: the filtered subset has ONE null (passes); the whole
        table has three (would fail). The filter changes the verdict."""
        passing, _ = _run(
            make_sqlite_db,
            "f_thr_pass.db",
            [_rule("NOT NULL", {}, column="email", filter_spec=ACTIVE, thresholds={"fail_at": 2})],
        )
        assert passing == []
        failing, _ = _run(
            make_sqlite_db,
            "f_thr_fail.db",
            [_rule("NOT NULL", {}, column="email", thresholds={"fail_at": 2})],
        )
        assert len(failing) == 1


class TestTheBindsFollowTheStatementOrder:
    """The statement projects the SELECT list before the FROM, so the binds
    do too — found 2026-12-14 while building the 1.6c samples, and it was a
    false-clean-bill defect.

    The engine used to pass the filter's binds *ahead of* the expression's,
    but the derived table lives in the FROM clause, which the statement text
    places after the whole SELECT list — so a filtered RANGE/REGEX rule
    bound the filter value to the expression's first placeholder and the
    subset predicate to a bound meant for a range edge. The verdicts the
    tests below assert are the hand-counted ones; the pre-fix engine
    reported zero violations for both (the filter matched nothing, and a
    filtered set of zero rows counts zero violations — the empty-subset
    verdict, fed the wrong numbers).
    """

    def test_a_filtered_range_counts_its_own_violations(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """RANGE [0, 25] over amount, restricted to active rows: amounts
        10 and 20 are inside, 30 (row 4) is outside. One violation — the
        filter value must not land on the range's first bound."""
        issues, _ = _run(
            make_sqlite_db,
            "f_bind_range.db",
            [
                _rule(
                    "RANGE",
                    {"min": 0, "max": 25},
                    column="amount",
                    dimension="validity",
                    filter_spec=ACTIVE,
                )
            ],
        )
        assert len(issues) == 1
        assert issues[0].evidence["out_of_range_count"] == 1

    def test_a_filtered_regex_counts_its_own_violations(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """'^b@' over email, restricted to active rows: the non-NULL active
        emails are 'a@x.com' (row 1, does not match) and 'b@x.com' (row 4,
        matches). One violation — and the pattern must not be bound to the
        filter's placeholder."""
        issues, _ = _run(
            make_sqlite_db,
            "f_bind_regex.db",
            [
                _rule(
                    "REGEX",
                    {"pattern": "^b@"},
                    column="email",
                    dimension="validity",
                    filter_spec=ACTIVE,
                )
            ],
        )
        assert len(issues) == 1
        assert issues[0].evidence["non_matching_count"] == 1

    def test_rules_with_the_same_filter_share_one_scan(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The grouping promise, measured: two filtered rules over one
        filter are one group and one statement. Pre-fix the group's binds
        carried the filter value once per rule while the statement's FROM
        carried one placeholder — the bind count did not match, the group
        failed, and the retry path ran each rule alone: correct verdicts by
        accident, at twice the scans, with the sharing claim quietly false.
        """
        import dqt.sql.rules as rules_module
        from tests.counting import CountingConnection

        db_file = make_sqlite_db("f_share.db", SEED)
        config = ConnectionConfig(id="s", dsn=f"sqlite:///{db_file}")
        tables = discover_schema(config)
        real_connect = rules_module.get_connection
        seen: list[str] = []

        def counting_connect(connection_config: ConnectionConfig) -> Any:
            wrapper = CountingConnection(real_connect(connection_config))
            wrapper.statements = seen
            return wrapper

        monkeypatch.setattr(rules_module, "get_connection", counting_connect)
        rules = [
            _rule("NOT NULL", {}, column="email", filter_spec=ACTIVE),
            _rule("NOT NULL", {}, column="amount", filter_spec=ACTIVE),
        ]
        apply_rules("run-1", config, rules, tables)

        assert len(seen) == 1, f"the same filter should share the scan: {seen}"

    def test_rules_with_different_filters_do_not_share(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The guard on the other side: identical from_clause text with
        different filter values is two populations — one placeholder can
        hold one value — so they must not share a statement."""
        import dqt.sql.rules as rules_module
        from tests.counting import CountingConnection

        db_file = make_sqlite_db("f_noshare.db", SEED)
        config = ConnectionConfig(id="s", dsn=f"sqlite:///{db_file}")
        tables = discover_schema(config)
        real_connect = rules_module.get_connection
        seen: list[str] = []

        def counting_connect(connection_config: ConnectionConfig) -> Any:
            wrapper = CountingConnection(real_connect(connection_config))
            wrapper.statements = seen
            return wrapper

        monkeypatch.setattr(rules_module, "get_connection", counting_connect)
        rules = [
            _rule("NOT NULL", {}, column="email", filter_spec=ACTIVE),
            _rule(
                "NOT NULL",
                {},
                column="email",
                filter_spec={"column": "status", "op": "equals", "value": "inactive"},
            ),
        ]
        apply_rules("run-1", config, rules, tables)

        assert len(seen) == 2, f"different filters must not share: {seen}"


class TestTheRefusals:
    """Everything outside v1's scope is refused by name, never ignored."""

    @pytest.mark.parametrize(
        ("expression", "params", "dimension", "column"),
        [
            # Column-level: one target, addressed by its column.
            ("REFERENCE", {"values": ["a@x.com", "b@x.com"]}, "validity", "email"),
            # Table-level: one target per table; a column_pattern would
            # match nothing, so the scope carries none.
            ("UNIQUE_TOGETHER", {"columns": ["id", "status"]}, "uniqueness", None),
            ("FRESHNESS", {"column": "email", "max_age": 1, "unit": "day"}, "timeliness", None),
            ("ROW_COUNT", {"min": 1}, "completeness", None),
            ("SCHEMA_MATCH", {"reference_table": "orders"}, "consistency", None),
        ],
    )
    def test_the_unsupported_expressions_are_refused_by_name(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        expression: str,
        params: dict[str, Any],
        dimension: str,
        column: str | None,
    ) -> None:
        issues, runs = _run(
            make_sqlite_db,
            f"f_refuse_{expression.replace(' ', '_')}.db",
            [
                _rule(
                    expression,
                    params,
                    column=column,
                    dimension=dimension,
                    filter_spec=ACTIVE,
                )
            ],
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "filter" in issues[0].message.lower()
        assert runs[0].targets_error == 1

    def test_an_unknown_column_is_refused(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        issues, runs = _run(
            make_sqlite_db,
            "f_badcol.db",
            [
                _rule(
                    "NOT NULL",
                    {},
                    column="email",
                    filter_spec={"column": "no_such_col", "op": "equals", "value": 1},
                )
            ],
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "no_such_col" in issues[0].message
        assert runs[0].targets_error == 1

    def test_the_message_points_at_the_v1_set(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """A refusal that does not say what IS supported sends the reader
        to a diff; the repo's rule is that refusals name the fix."""
        issues, _ = _run(
            make_sqlite_db,
            "f_msg.db",
            [_rule("ROW_COUNT", {"min": 1}, filter_spec=ACTIVE)],
        )
        assert "NOT NULL" in issues[0].message
        assert "REGEX" in issues[0].message


class TestCheckCliEndToEnd:
    """The filter reaches `dqt check` with no CLI change."""

    def test_a_filtered_rule_gates_on_its_subset(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        tmp_path: Path,
    ) -> None:
        from dqt import cli

        rules_file = tmp_path / "rules.json"
        rules_file.write_text(
            json.dumps(
                {
                    "rules": [
                        {
                            "name": "active_emails_complete",
                            "dimension": "completeness",
                            "severity": "error",
                            "scope": {"table_pattern": "orders", "column_pattern": "email"},
                            "expression": "NOT NULL",
                            "params": {},
                            "filter": {"column": "status", "op": "equals", "value": "active"},
                            "thresholds": {"warn_at": 5, "fail_at": 10},
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        database = make_sqlite_db("f_cli.db", SEED)

        original = sys.argv
        sys.argv = [
            "dqt",
            "check",
            "--dsn",
            f"sqlite:///{database}",
            "--rules",
            str(rules_file),
        ]
        try:
            with pytest.raises(SystemExit) as raised:
                cli.main()
        finally:
            sys.argv = original

        # One null among the two active rows; warn_at 5 keeps it under the
        # fail bound — the warn tier, which an error gate ignores.
        assert raised.value.code == 0
