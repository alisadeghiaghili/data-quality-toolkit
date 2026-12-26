"""Table-level rules (`F5`).

Every rule DQT could express was about one column. `RuleScope` has always
had a `column_pattern` that may be omitted, and the matcher has always
handled a `None` column, but nothing ever compiled a check at table scope --
so `dqt_competitors.md` recorded F5 as `NOT MET` with the note "column scope
only".

The three added here are the three F5 names, in the safe form of each:

* **`UNIQUE_TOGETHER`** -- duplication. A composite key that the schema does
  not declare. `(order_id, line_no)` being unique is a constraint a DBA
  knows and the database often does not.
* **`FOREIGN_KEY`** -- referential integrity, *declared* rather than
  discovered. `F2` finds orphans behind constraints the database enforces;
  this finds them behind the relationships it does not, which is where they
  actually accumulate.
* **`CONDITIONAL_NOT_NULL`** -- a conditional constraint. "When `status` is
  `shipped`, `shipped_at` must be set" is the shape of most real ones.

**None of them takes SQL from the user.** Column and table names go through
the dialect's quoting path and values are bound parameters, which is
`AGENTS.md`'s SQL-safety rule with no exceptions. A rule carrying a raw
predicate would be more expressive and would hand a config file the ability
to write arbitrary SQL; that remains undecided in `docs/BACKLOG.md` §3 and is
not settled here by implementing it.

**Cost.** `CONDITIONAL_NOT_NULL` is a plain `SUM(CASE ...)`, so it still
rides in the *same* aggregate statement as the column-level checks.
`UNIQUE_TOGETHER` and `FOREIGN_KEY` pay for a statement of their own: a
one-row derived table in the FROM clause (the shape the reconciliation
compiler uses). They used to ride along as scalar subqueries, but a scalar
subquery in `SELECT ... FROM <empty table>` returns zero rows, so an empty
table produced an evaluation error instead of a verdict (NEW-P, fixed
2026-12-15). The grouping/anti-join read is the same work it always was --
what changed is that it is no longer glued to a neighbour's statement.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from dqt.common.models import ConnectionConfig, RuleConfig, RuleScope
from dqt.sql.rules import apply_rules
from dqt.sql.schema_discovery import discover_schema
from tests.counting import CountingConnection

# Hand-derived from the rows below:
#   (order_id, line_no) : (1,1) appears twice -> ONE duplicated combination,
#                         even though neither column alone is unique.
#   customer_id         : 77 has no customer -> ONE orphan. NULL is not one.
#   status/shipped_at   : row 4 is 'shipped' with no shipped_at -> ONE breach.
#                         Row 5 is 'pending' with no shipped_at, which is fine.
SEEDED = """
    CREATE TABLE customers (id INTEGER PRIMARY KEY);
    CREATE TABLE order_lines (
        id INTEGER PRIMARY KEY,
        order_id INTEGER,
        line_no INTEGER,
        customer_id INTEGER,
        status TEXT,
        shipped_at TEXT
    );
    INSERT INTO customers (id) VALUES (1), (2);
    INSERT INTO order_lines (id, order_id, line_no, customer_id, status, shipped_at) VALUES
        (1, 1, 1, 1,    'shipped', '2026-01-01'),
        (2, 1, 2, 2,    'shipped', '2026-01-02'),
        (3, 2, 1, 77,   'pending', NULL),
        (4, 1, 1, NULL, 'shipped', NULL),
        (5, 3, 1, 1,    'pending', NULL);
"""

# ``order_lines`` exists and is empty: an empty staging table is a state to
# report on, not an error (NEW-P). ``customers`` holds rows so the foreign
# key has a real parent to miss against.
EMPTY_SEEDED = """
    CREATE TABLE customers (id INTEGER PRIMARY KEY);
    INSERT INTO customers (id) VALUES (1), (2);
    CREATE TABLE order_lines (
        id INTEGER PRIMARY KEY,
        order_id INTEGER,
        line_no INTEGER,
        customer_id INTEGER,
        status TEXT,
        shipped_at TEXT
    );
"""

# Hand-derived truth, read off the INSERT literal:
#   (city, code)   : ('تهران', 1) appears twice -> ONE duplicated combination.
#                    The two Shiraz rows are NOT duplicates of each other:
#                    ``شيراز`` carries an Arabic yeh (U+064A) and ``شیراز``
#                    the Persian one (U+06CC); the rules engine compares
#                    values exactly as stored — folding is an opt-in concern
#                    that lives in classification, not here.
#   orders_fa      : ``مشتری_ج`` has no customer row -> ONE orphan;
#                    ``مشتری_الف`` matches.
PERSIAN_SEEDED = """
    CREATE TABLE deliveries (city TEXT, code INTEGER);
    INSERT INTO deliveries (city, code) VALUES
        ('تهران', 1),
        ('تهران', 1),
        ('شيراز', 2),
        ('شیراز', 2);
    CREATE TABLE customers_fa (id TEXT PRIMARY KEY);
    INSERT INTO customers_fa (id) VALUES ('مشتری_الف'), ('مشتری_ب');
    CREATE TABLE orders_fa (oid INTEGER PRIMARY KEY, customer TEXT);
    INSERT INTO orders_fa (oid, customer) VALUES (1, 'مشتری_الف'), (2, 'مشتری_ج');
"""


def _run(
    make_sqlite_db: Callable[[str, str], Path], name: str, rule: RuleConfig
) -> tuple[list[object], list[object]]:
    """Evaluate one rule against the seeded database.

    Args:
        make_sqlite_db: Factory fixture building a SQLite file.
        name: Distinct database filename.
        rule: The rule to evaluate.

    Returns:
        The issues and the per-rule summaries.

    Example:
        issues, runs = _run(make_sqlite_db, "a.db", rule)
    """
    db_file = make_sqlite_db(name, SEEDED)
    config = ConnectionConfig(id="s", dsn=f"sqlite:///{db_file}")
    return apply_rules("run-1", config, [rule], discover_schema(config))


def _rule(expression: str, params: dict[str, object]) -> RuleConfig:
    """Build a table-scoped rule against ``order_lines``.

    Args:
        expression: The rule expression.
        params: Its parameters.

    Returns:
        The rule.

    Example:
        rule = _rule("UNIQUE_TOGETHER", {"columns": ["order_id"]})
    """
    return RuleConfig(
        name=expression.lower(),
        dimension="uniqueness",
        severity="error",
        scope=RuleScope(table_pattern="order_lines"),
        expression=expression,
        params=params,
    )


class TestUniqueTogether:
    """A composite key the database does not declare."""

    def test_a_duplicated_combination_is_reported(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """``(1, 1)`` appears twice. Neither column alone is unique.

        That is the whole reason this cannot be expressed as two column
        rules: ``order_id`` repeats legitimately, ``line_no`` repeats
        legitimately, and only the pair is a constraint.
        """
        issues, _ = _run(
            make_sqlite_db,
            "unique-together.db",
            _rule("UNIQUE_TOGETHER", {"columns": ["order_id", "line_no"]}),
        )

        assert len(issues) == 1
        assert "1" in issues[0].message  # type: ignore[attr-defined]

    def test_a_genuinely_unique_combination_passes(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """``(id, order_id)`` is unique because ``id`` is a primary key."""
        issues, _ = _run(
            make_sqlite_db,
            "unique-together-clean.db",
            _rule("UNIQUE_TOGETHER", {"columns": ["id", "order_id"]}),
        )

        assert issues == []

    def test_it_runs_once_for_the_table_not_once_per_column(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """A table-scoped rule has one target, whatever the column count.

        ``order_lines`` has six columns. A rule compiled per column would
        report six targets and evaluate the same check six times.
        """
        _, runs = _run(
            make_sqlite_db,
            "unique-together-targets.db",
            _rule("UNIQUE_TOGETHER", {"columns": ["order_id", "line_no"]}),
        )

        assert runs[0].targets_checked == 1  # type: ignore[attr-defined]

    def test_a_missing_column_list_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """A rule that cannot describe a check must not pass silently.

        Reported as an error issue rather than raised, matching how every
        other malformed rule behaves -- one bad rule does not abort a run.
        """
        issues, runs = _run(
            make_sqlite_db, "unique-together-empty.db", _rule("UNIQUE_TOGETHER", {})
        )

        assert runs[0].targets_error == 1  # type: ignore[attr-defined]
        assert issues


class TestForeignKeyRule:
    """Referential integrity for relationships the database does not enforce."""

    def test_an_orphan_is_reported(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        """``customer_id`` 77 has no customer, and no constraint says so.

        `F2` finds orphans behind declared constraints. This finds them
        behind the ones nobody declared, which is where they accumulate --
        an undeclared relationship is exactly the one nothing was protecting.
        """
        issues, _ = _run(
            make_sqlite_db,
            "fk-rule.db",
            _rule(
                "FOREIGN_KEY",
                {
                    "columns": ["customer_id"],
                    "references_table": "customers",
                    "references_columns": ["id"],
                },
            ),
        )

        assert len(issues) == 1
        assert "1" in issues[0].message  # type: ignore[attr-defined]

    def test_a_null_reference_is_not_an_orphan(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """Row 4 has no ``customer_id``. The count is 1, not 2.

        The same rule `F2` had to get right, restated here because this is a
        different code path and would fail the same way.
        """
        issues, _ = _run(
            make_sqlite_db,
            "fk-rule-null.db",
            _rule(
                "FOREIGN_KEY",
                {
                    "columns": ["customer_id"],
                    "references_table": "customers",
                    "references_columns": ["id"],
                },
            ),
        )

        assert "2" not in issues[0].message  # type: ignore[attr-defined]

    def test_a_foreign_key_without_a_reference_table_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """FOREIGN_KEY must know what it references; refuse by name, at compile."""
        issues, runs = _run(
            make_sqlite_db,
            "fk-no-ref-table.db",
            _rule("FOREIGN_KEY", {"columns": ["customer_id"]}),
        )
        assert runs[0].targets_error == 1  # type: ignore[attr-defined]
        assert len(issues) == 1  # type: ignore[attr-defined]
        assert "references_table" in issues[0].message  # type: ignore[attr-defined]

    def test_a_foreign_key_without_reference_columns_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """A reference table with no columns to match is not a check."""
        issues, runs = _run(
            make_sqlite_db,
            "fk-no-ref-cols.db",
            _rule(
                "FOREIGN_KEY",
                {"columns": ["customer_id"], "references_table": "customers"},
            ),
        )
        assert runs[0].targets_error == 1  # type: ignore[attr-defined]
        assert len(issues) == 1  # type: ignore[attr-defined]
        assert "references_columns" in issues[0].message  # type: ignore[attr-defined]


class TestConditionalNotNull:
    """The shape most real conditional constraints take."""

    def test_a_breach_is_reported(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        """Row 4 is ``shipped`` with no ``shipped_at``. One breach.

        Rows 3 and 5 are ``pending`` with no ``shipped_at``, which is
        correct and must not be counted -- the condition is what makes this
        different from a plain NOT NULL rule.
        """
        issues, _ = _run(
            make_sqlite_db,
            "conditional.db",
            _rule(
                "CONDITIONAL_NOT_NULL",
                {"when_column": "status", "when_equals": "shipped", "then_column": "shipped_at"},
            ),
        )

        assert len(issues) == 1
        assert "1" in issues[0].message  # type: ignore[attr-defined]

    def test_rows_failing_the_condition_are_ignored(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """Nothing is ``cancelled``, so nothing is required and nothing fails."""
        issues, _ = _run(
            make_sqlite_db,
            "conditional-none.db",
            _rule(
                "CONDITIONAL_NOT_NULL",
                {
                    "when_column": "status",
                    "when_equals": "cancelled",
                    "then_column": "shipped_at",
                },
            ),
        )

        assert issues == []


class TestNoRuleTakesRawSql:
    """`AGENTS.md`'s SQL-safety rule, applied to the surface that most invites breaking it."""

    def test_the_value_is_bound_and_not_interpolated(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """A value that would break out of a quoted literal must not.

        If ``when_equals`` were interpolated, this value would close the
        string and comment out the rest of the statement. It is a bound
        parameter, so it is simply a value that matches nothing.
        """
        issues, runs = _run(
            make_sqlite_db,
            "conditional-injection.db",
            _rule(
                "CONDITIONAL_NOT_NULL",
                {
                    "when_column": "status",
                    "when_equals": "shipped' OR '1'='1",
                    "then_column": "shipped_at",
                },
            ),
        )

        assert runs[0].targets_error == 0  # type: ignore[attr-defined]
        assert issues == []

    def test_a_column_name_that_is_not_a_column_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """Identifiers cannot be bound, so they are validated against the table.

        Quoting alone would turn ``x"; DROP TABLE`` into a harmless quoted
        name, but it would also let a rule name a column that does not exist
        and fail as a driver error mid-scan. Checking membership first
        reports it as the configuration mistake it is.
        """
        _, runs = _run(
            make_sqlite_db,
            "unique-together-bad-column.db",
            _rule("UNIQUE_TOGETHER", {"columns": ["order_id", 'x"; DROP TABLE customers; --']}),
        )

        assert runs[0].targets_error == 1  # type: ignore[attr-defined]


class TestEmptyTablesGetVerdicts:
    """NEW-P: an empty table is a state to report on, not an error.

    The hand-derived truth for every test here is the same: zero rows means
    zero violations. An empty ``order_lines`` has no duplicated combination
    and no orphan row, and both facts are verdicts (a pass), not evaluation
    errors. While these checks rode the shared aggregate statement as scalar
    subqueries, ``SELECT <subquery> FROM <empty table>`` returned zero rows
    and the run surfaced ``'NoneType' object is not iterable`` for a table
    that is simply empty — exactly when a DBA most wants the verdict.
    """

    def _run_empty(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        name: str,
        rule: RuleConfig,
    ) -> tuple[list[object], list[object]]:
        """Evaluate one rule against the empty-table database.

        Args:
            make_sqlite_db: Factory fixture building a SQLite file.
            name: Distinct database filename.
            rule: The rule to evaluate.

        Returns:
            The issues and the per-rule summaries.

        Example:
            issues, runs = self._run_empty(make_sqlite_db, "a.db", rule)
        """
        db_file = make_sqlite_db(name, EMPTY_SEEDED)
        config = ConnectionConfig(id="s", dsn=f"sqlite:///{db_file}")
        return apply_rules("run-1", config, [rule], discover_schema(config))

    def test_unique_together_on_an_empty_table_is_a_verdict(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """No rows, no duplicated combination: a pass, with a checked target."""
        issues, runs = self._run_empty(
            make_sqlite_db,
            "empty-unique-together.db",
            _rule("UNIQUE_TOGETHER", {"columns": ["order_id", "line_no"]}),
        )

        assert runs[0].targets_error == 0  # type: ignore[attr-defined]
        assert runs[0].targets_checked == 1  # type: ignore[attr-defined]
        assert issues == []

    def test_foreign_key_on_an_empty_table_is_a_verdict(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """No child rows, no orphans: a pass. The parent holding rows is the
        point — the emptiness that matters is the checked table's."""
        issues, runs = self._run_empty(
            make_sqlite_db,
            "empty-foreign-key.db",
            _rule(
                "FOREIGN_KEY",
                {
                    "columns": ["customer_id"],
                    "references_table": "customers",
                    "references_columns": ["id"],
                },
            ),
        )

        assert runs[0].targets_error == 0  # type: ignore[attr-defined]
        assert issues == []


class TestPersianFixturesOnTheTableLevelShapes:
    """`AGENTS.md`: rules are text-touching code paths; Persian is the fixture.

    Both hand-derived truths come from reading ``PERSIAN_SEEDED``: the Tehran
    pair is the only duplicated combination (the Shiraz pair differs by yeh
    codepoint, and the rules engine compares values exactly as stored), and
    ``مشتری_ج`` is the only orphan.
    """

    def _run_persian(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        name: str,
        rule: RuleConfig,
    ) -> tuple[list[object], list[object]]:
        """Evaluate one rule against the Persian fixture database.

        Args:
            make_sqlite_db: Factory fixture building a SQLite file.
            name: Distinct database filename.
            rule: The rule to evaluate.

        Returns:
            The issues and the per-rule summaries.

        Example:
            issues, runs = self._run_persian(make_sqlite_db, "a.db", rule)
        """
        db_file = make_sqlite_db(name, PERSIAN_SEEDED)
        config = ConnectionConfig(id="s", dsn=f"sqlite:///{db_file}")
        return apply_rules("run-1", config, [rule], discover_schema(config))

    def test_persian_combinations_group_exactly(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """One duplicated combination — the Tehran pair — through the
        one-row derived-table shape, with the Yeh/ی distinction preserved."""
        rule = RuleConfig(
            name="ut_fa",
            dimension="uniqueness",
            severity="error",
            scope=RuleScope(table_pattern="deliveries"),
            expression="UNIQUE_TOGETHER",
            params={"columns": ["city", "code"]},
        )
        issues, runs = self._run_persian(make_sqlite_db, "persian-ut.db", rule)

        assert runs[0].targets_error == 0  # type: ignore[attr-defined]
        assert len(issues) == 1  # type: ignore[attr-defined]
        assert issues[0].evidence["duplicated_combinations"] == 1  # type: ignore[attr-defined]

    def test_persian_foreign_keys_find_the_orphan(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """``مشتری_ج`` references no customer: exactly one orphan, counted
        through the one-row derived-table shape on Persian text keys."""
        rule = RuleConfig(
            name="fk_fa",
            dimension="referential_integrity",
            severity="error",
            scope=RuleScope(table_pattern="orders_fa"),
            expression="FOREIGN_KEY",
            params={
                "columns": ["customer"],
                "references_table": "customers_fa",
                "references_columns": ["id"],
            },
        )
        issues, runs = self._run_persian(make_sqlite_db, "persian-fk.db", rule)

        assert runs[0].targets_error == 0  # type: ignore[attr-defined]
        assert len(issues) == 1  # type: ignore[attr-defined]
        assert issues[0].evidence["orphan_rows"] == 1  # type: ignore[attr-defined]


class TestTableLevelAndColumnLevelVerdictsCoexist:
    """The regrouped statements still attribute every verdict to its rule."""

    def test_a_table_rule_and_a_column_rule_both_report(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """Hand-derived from ``SEEDED``: ``shipped_at`` is NULL on rows 3, 4
        and 5 (null_count 3 of 5), and ``(order_id, line_no)`` = ``(1, 1)``
        appears twice (one duplicated combination). Two rules, two issues,
        zero evaluation errors — whichever statements they run in."""
        not_null = RuleConfig(
            name="nn_status",
            dimension="completeness",
            severity="error",
            scope=RuleScope(table_pattern="order_lines", column_pattern="shipped_at"),
            expression="NOT NULL",
            params={},
        )
        unique_together = _rule("UNIQUE_TOGETHER", {"columns": ["order_id", "line_no"]})
        db_file = make_sqlite_db("mixed-verdicts.db", SEEDED)
        config = ConnectionConfig(id="s", dsn=f"sqlite:///{db_file}")
        issues, runs = apply_rules(
            "run-1", config, [not_null, unique_together], discover_schema(config)
        )

        by_rule = {issue.rule_name: issue for issue in issues}  # type: ignore[attr-defined]
        assert set(by_rule) == {"nn_status", "unique_together"}
        assert by_rule["nn_status"].evidence == {"null_count": 3, "total_rows": 5}  # type: ignore[attr-defined]
        assert by_rule["unique_together"].evidence["duplicated_combinations"] == 1  # type: ignore[attr-defined]
        assert all(run.targets_error == 0 for run in runs)  # type: ignore[attr-defined]


class TestTheCostIsCountedNotAssumed:
    """The one-row derived-table shape pays for its own statement; the
    docstrings say so, so a test pins it — counted, not timed, for the reason
    ``test_rules_cost.py`` gives."""

    def _statements_for(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        monkeypatch: pytest.MonkeyPatch,
        rules: list[RuleConfig],
    ) -> list[str]:
        """Run *rules* against the seeded database and record every statement.

        Args:
            make_sqlite_db: Factory fixture building a SQLite file.
            monkeypatch: Hands the engine a counting connection.
            rules: The rules to evaluate.

        Returns:
            Every SQL statement the engine ran, in order.

        Example:
            statements = self._statements_for(make_sqlite_db, monkeypatch, [rule])
        """
        import dqt.sql.rules as rules_module

        db_file = make_sqlite_db("cost-count.db", SEEDED)
        config = ConnectionConfig(id="cost", dsn=f"sqlite:///{db_file}")
        seen: list[str] = []
        real_connect = rules_module.get_connection

        def counting_connect(connection_config: ConnectionConfig) -> Any:
            wrapper = CountingConnection(real_connect(connection_config))
            wrapper.statements = seen
            return wrapper

        monkeypatch.setattr(rules_module, "get_connection", counting_connect)
        apply_rules("run-cost", config, rules, discover_schema(config))
        return seen

    def test_a_unique_together_rule_owns_its_statement(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A column rule and a UNIQUE_TOGETHER rule on one table cost two
        statements: the shared batch, and the one-row derived table. The
        derived table is why an empty table answers a verdict (NEW-P)."""
        column_rule = RuleConfig(
            name="nn_status",
            dimension="completeness",
            severity="error",
            scope=RuleScope(table_pattern="order_lines", column_pattern="status"),
            expression="NOT NULL",
            params={},
        )
        statements = self._statements_for(
            make_sqlite_db,
            monkeypatch,
            [column_rule, _rule("UNIQUE_TOGETHER", {"columns": ["order_id", "line_no"]})],
        )

        assert len(statements) == 2, f"expected batch + own statement: {statements}"
        assert any("dqt_unique_together" in s for s in statements), statements

    def test_conditional_not_null_still_rides_the_batch(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The fix was surgical: CONDITIONAL_NOT_NULL is a plain
        ``SUM(CASE ...)``, answers one row even on an empty table, and still
        shares the column-level batch — one statement for both rules."""
        column_rule = RuleConfig(
            name="nn_status",
            dimension="completeness",
            severity="error",
            scope=RuleScope(table_pattern="order_lines", column_pattern="status"),
            expression="NOT NULL",
            params={},
        )
        statements = self._statements_for(
            make_sqlite_db,
            monkeypatch,
            [
                column_rule,
                _rule(
                    "CONDITIONAL_NOT_NULL",
                    {
                        "when_column": "status",
                        "when_equals": "shipped",
                        "then_column": "shipped_at",
                    },
                ),
            ],
        )

        assert len(statements) == 1, f"expected one shared statement: {statements}"
