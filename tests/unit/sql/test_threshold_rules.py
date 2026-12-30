"""The threshold ladder in the engine (Phase 1.5a).

The semantics under test, stated once so the tests below have a contract:

- A rule with ``thresholds`` evaluates its violation count against a
  ladder of up to three bounds: warn, fail, and (since parity DQT-03)
  critical. **Zero violations always pass**, whatever the bounds say.
  Bounds are **inclusive** (count >= bound reaches the tier).
- Reaching the fail bound produces an issue at the rule's own severity;
  reaching only the warn bound produces one at ``"warning"`` — the warn
  tier's severity is ``warning`` by definition, whatever the rule says.
  Reaching the critical bound reports at ``"critical"`` — the third rung
  is an escalation the rule file decides, not a description of the rule.
  Reaching no bound produces nothing. Two-tier ladders behave exactly as
  before the third rung existed.
- Percent bounds are of the population the expression actually checks: the
  total row count for NOT NULL / UNIQUE / RANGE / REGEX, the non-NULL
  checked count for REFERENCE (NULLs are not checked, so they are not in
  the denominator), and are refused for the table-level expressions, whose
  aggregates do not compute a row count.
- ``thresholds`` on an expression that produces no violation count (FRESHNESS,
  ROW_COUNT, SCHEMA_MATCH, the reconciliation pair — each of which has its
  own knob) is a compile-time error issue, not a silently ignored key.
- ``enabled: false`` skips the rule before any compile; the run summary
  still names it, with zero targets. Silence would repeat NEW-Q.

The CLI tests carry the feature's point: a warn-tier finding must NOT fail
a ``--fail-on error`` gate, and must fail ``--fail-on warning``.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from dqt.common.models import ConnectionConfig, RuleConfig, RuleScope, RuleThresholds
from dqt.sql.rules import apply_rules
from dqt.sql.schema_discovery import discover_schema

SEED = """
    CREATE TABLE nulls_tbl (id INTEGER PRIMARY KEY, email TEXT);
    INSERT INTO nulls_tbl (id, email) VALUES
        (1, NULL),(2, NULL),(3, NULL),
        (4,'a@x'),(5,'b@x'),(6,'c@x'),(7,'d@x'),(8,'e@x'),(9,'f@x'),(10,'g@x');
    CREATE TABLE clean_tbl (id INTEGER PRIMARY KEY, email TEXT);
    INSERT INTO clean_tbl (id, email) VALUES (1,'a@x'),(2,'b@x');
    CREATE TABLE statuses (id INTEGER PRIMARY KEY, status TEXT);
    INSERT INTO statuses (id, status) VALUES
        (1,'OPEN'),(2,'OPEN'),(3,'OPEN'),(4,'OPEN'),(5,'OPEN'),(6,'OPEN'),(7,'OPEN'),
        (8,'GHOST'),(9,'GHOST'),(10,'GHOST');
    CREATE TABLE codes (id INTEGER PRIMARY KEY, code INTEGER);
    INSERT INTO codes (id, code) VALUES
        (1,1),(2,1),(3,1),(4,1),(5,1),(6,2),(7,2),(8,2),(9,3),(10,3);
    CREATE TABLE pairs (a INTEGER, b INTEGER);
    INSERT INTO pairs (a, b) VALUES (1,1),(1,1),(1,1),(2,2),(2,2);
"""


def _rule(
    expression: str,
    params: dict[str, Any],
    *,
    table: str,
    column: str | None = None,
    dimension: str = "completeness",
    severity: str = "error",
    thresholds: dict[str, Any] | None = None,
    enabled: bool = True,
) -> RuleConfig:
    """Build one rule.

    Args:
        expression: The rule expression.
        params: Expression parameters.
        table: Target table pattern.
        column: Target column pattern, or None for table-level.
        dimension: A closed-set dimension.
        severity: The rule's severity — the fail tier's severity.
        thresholds: The ladder, as a dict, or None.
        enabled: Whether the rule runs at all.

    Returns:
        The rule.

    Example:
        rule = _rule("NOT NULL", {}, table="nulls_tbl", column="email",
                     thresholds={"warn_at": 1, "fail_at": 10})
    """
    kwargs: dict[str, Any] = {
        "name": f"{expression.lower().replace(' ', '_')}_{table}",
        "dimension": dimension,
        "severity": severity,
        "scope": RuleScope(table_pattern=table, column_pattern=column),
        "expression": expression,
        "params": params,
        "enabled": enabled,
    }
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


def _not_null_rule(**kwargs: Any) -> RuleConfig:
    """A NOT NULL rule over nulls_tbl.email (3 NULLs of 10 rows).

    Args:
        **kwargs: Forwarded to :func:`_rule`.

    Returns:
        The rule.

    Example:
        rule = _not_null_rule(thresholds={"warn_at": 1, "fail_at": 10})
    """
    return _rule("NOT NULL", {}, table="nulls_tbl", column="email", **kwargs)


class TestTheLadderSemantics:
    """Count and percent bounds, both tiers, both directions."""

    def test_between_the_bounds_produces_a_warning(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """3 NULLs, warn_at 1, fail_at 10: the warn tier, at "warning" even
        though the rule's severity is "error"."""
        issues, runs = _run(
            make_sqlite_db,
            "tl_warn.db",
            [_not_null_rule(thresholds={"warn_at": 1, "fail_at": 10})],
        )
        assert len(issues) == 1
        assert issues[0].severity == "warning"
        assert issues[0].evidence["threshold_tier"] == "warn"
        assert "warn tier" in issues[0].message or "warn" in issues[0].message
        assert runs[0].targets_failed == 1
        assert runs[0].targets_error == 0

    def test_reaching_the_fail_bound_uses_the_rule_severity(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        issues, _ = _run(
            make_sqlite_db,
            "tl_fail.db",
            [_not_null_rule(thresholds={"warn_at": 1, "fail_at": 3})],
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert issues[0].evidence["threshold_tier"] == "fail"

    def test_below_both_bounds_produces_nothing(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        issues, _ = _run(
            make_sqlite_db,
            "tl_below.db",
            [_not_null_rule(thresholds={"warn_at": 5, "fail_at": 10})],
        )
        assert issues == []

    def test_a_fail_only_ladder_silences_everything_below_it(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """The noise-reduction case: "error only when there are 10+ NULLs"
        — 3 NULLs produce nothing, not a warning."""
        issues, _ = _run(
            make_sqlite_db,
            "tl_fo.db",
            [_not_null_rule(thresholds={"fail_at": 10})],
        )
        assert issues == []

    def test_bounds_are_inclusive(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        """3 NULLs with fail_at 3: the boundary belongs to the tier."""
        issues, _ = _run(
            make_sqlite_db,
            "tl_incl.db",
            [_not_null_rule(thresholds={"fail_at": 3})],
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"

    def test_zero_violations_always_pass(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        """Even warn_at 0 on a clean column: no violations, no issue. A
        ladder cannot invent a finding out of clean data."""
        issues, _ = _run(
            make_sqlite_db,
            "tl_clean.db",
            [_rule("NOT NULL", {}, table="clean_tbl", column="email", thresholds={"warn_at": 0})],
        )
        assert issues == []

    def test_percent_bounds_use_the_row_count(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """3 NULLs of 10 rows = 30%: warn at 10% fires, fail at 50% does
        not."""
        issues, _ = _run(
            make_sqlite_db,
            "tl_pct.db",
            [_not_null_rule(thresholds={"warn_percent_at": 10, "fail_percent_at": 50})],
        )
        assert len(issues) == 1
        assert issues[0].evidence["threshold_tier"] == "warn"

    def test_percent_fail_bound_fires(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        issues, _ = _run(
            make_sqlite_db,
            "tl_pctf.db",
            [_not_null_rule(thresholds={"fail_percent_at": 25})],
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert issues[0].evidence["threshold_tier"] == "fail"

    def test_reference_percent_uses_the_checked_rows(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """REFERENCE's denominator is the non-NULL checked count: 3 GHOSTs
        of 10 checked = 30%."""
        issues, _ = _run(
            make_sqlite_db,
            "tl_ref.db",
            [
                _rule(
                    "REFERENCE",
                    {"values": ["OPEN", "CLOSED"]},
                    table="statuses",
                    column="status",
                    dimension="validity",
                    thresholds={"warn_percent_at": 15},
                )
            ],
        )
        assert len(issues) == 1
        assert issues[0].evidence["threshold_tier"] == "warn"

    def test_unique_counts_extra_rows(self, make_sqlite_db: Callable[[str, str], Path]) -> None:
        """codes: 10 rows, 3 distinct -> 7 extra duplicate rows. The count
        the ladder sees is the rule's own violation count."""
        issues, _ = _run(
            make_sqlite_db,
            "tl_uniq.db",
            [
                _rule(
                    "UNIQUE",
                    {},
                    table="codes",
                    column="code",
                    dimension="uniqueness",
                    thresholds={"warn_at": 1, "fail_at": 10},
                )
            ],
        )
        assert len(issues) == 1
        assert issues[0].evidence["threshold_tier"] == "warn"
        assert issues[0].evidence["duplicate_extra_rows"] == 7


class TestTheBoundariesOfTheBoundary:
    """What the ladder refuses, and the expressions it does not apply to."""

    def test_percent_bounds_are_refused_for_table_level_expressions(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """UNIQUE_TOGETHER's aggregate has no row count, so a percent bound
        has no denominator. The refusal names the fix."""
        issues, runs = _run(
            make_sqlite_db,
            "tl_tlpct.db",
            [
                _rule(
                    "UNIQUE_TOGETHER",
                    {"columns": ["a", "b"]},
                    table="pairs",
                    dimension="uniqueness",
                    thresholds={"warn_percent_at": 10},
                )
            ],
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert runs[0].targets_error == 1

    def test_count_bounds_work_for_table_level_expressions(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """pairs: two duplicate combinations. warn_at 1, fail_at 5 -> the
        warn tier, no row count needed."""
        issues, _ = _run(
            make_sqlite_db,
            "tl_tbl.db",
            [
                _rule(
                    "UNIQUE_TOGETHER",
                    {"columns": ["a", "b"]},
                    table="pairs",
                    dimension="uniqueness",
                    thresholds={"warn_at": 1, "fail_at": 5},
                )
            ],
        )
        assert len(issues) == 1
        assert issues[0].severity == "warning"

    @pytest.mark.parametrize(
        "expression,params,dimension",
        [
            ("FRESHNESS", {"column": "email", "max_age": 1, "unit": "day"}, "timeliness"),
            ("ROW_COUNT", {"min": 1}, "completeness"),
            ("SCHEMA_MATCH", {"reference_table": "clean_tbl"}, "consistency"),
            ("ROW_COUNT_MATCH", {"reference_table": "clean_tbl"}, "consistency"),
        ],
    )
    def test_thresholds_on_non_count_expressions_are_refused(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        expression: str,
        params: dict[str, Any],
        dimension: str,
    ) -> None:
        """Each of these has its own knob (max_age, min/max, a shape
        comparison, a tolerance); a ladder on top would be a second,
        contradictory threshold mechanism. Refused at compile time, named
        as an error issue — never silently ignored (NEW-Q)."""
        issues, runs = _run(
            make_sqlite_db,
            f"tl_refuse_{expression.replace(' ', '_')}.db",
            [
                _rule(
                    expression,
                    params,
                    table="nulls_tbl",
                    dimension=dimension,
                    thresholds={"warn_at": 1},
                )
            ],
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert runs[0].targets_error == 1

    def test_a_rule_without_thresholds_is_unchanged(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """The regression guard: 3 NULLs, no ladder, rule severity error —
        exactly what 1.8 produced."""
        issues, _ = _run(
            make_sqlite_db,
            "tl_none.db",
            [_not_null_rule()],
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "threshold_tier" not in issues[0].evidence


class TestEnabled:
    """``enabled: false`` skips the rule — visibly."""

    def test_a_disabled_rule_produces_nothing_but_is_named(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        issues, runs = _run(
            make_sqlite_db,
            "tl_disabled.db",
            [_not_null_rule(enabled=False)],
        )
        assert issues == []
        assert len(runs) == 1
        assert runs[0].rule_name == "not_null_nulls_tbl"
        assert runs[0].targets_checked == 0
        assert runs[0].targets_failed == 0
        assert runs[0].targets_error == 0

    def test_an_enabled_rule_is_the_default(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        issues, runs = _run(
            make_sqlite_db,
            "tl_enabled.db",
            [_not_null_rule()],
        )
        assert len(issues) == 1
        assert runs[0].targets_checked == 1


class TestCliEndToEnd:
    """The feature's point, through ``dqt check``: a warn-tier finding must
    not fail an error gate, and must fail a warning gate."""

    def _write_rules(self, tmp_path: Path, thresholds: dict[str, Any]) -> Path:
        rules_file = tmp_path / "rules.json"
        rules_file.write_text(
            json.dumps(
                {
                    "rules": [
                        {
                            "name": "nulls_laddered",
                            "dimension": "completeness",
                            "severity": "error",
                            "scope": {"table_pattern": "nulls_tbl", "column_pattern": "email"},
                            "expression": "NOT NULL",
                            "params": {},
                            "thresholds": thresholds,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        return rules_file

    def _run_cli(self, database: Path, rules_file: Path, *extra: str) -> int:
        from dqt import cli

        original = sys.argv
        sys.argv = [
            "dqt",
            "check",
            "--dsn",
            f"sqlite:///{database}",
            "--rules",
            str(rules_file),
            *extra,
        ]
        try:
            with pytest.raises(SystemExit) as raised:
                cli.main()
        finally:
            sys.argv = original
        return int(raised.value.code)

    def test_a_warn_tier_finding_does_not_fail_the_error_gate(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        tmp_path: Path,
    ) -> None:
        database = make_sqlite_db("tl_cli_warn.db", SEED)
        rules_file = self._write_rules(tmp_path, {"warn_at": 1, "fail_at": 10})

        assert self._run_cli(database, rules_file) == 0

    def test_a_warn_tier_finding_fails_the_warning_gate(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        tmp_path: Path,
    ) -> None:
        """Exit 2, not 1: ``WARNING_FINDINGS`` is the existing DQT-06 code
        for "warnings only, with a threshold that treats them as failing" —
        the ladder feeds it, it does not redefine it."""
        database = make_sqlite_db("tl_cli_warn2.db", SEED)
        rules_file = self._write_rules(tmp_path, {"warn_at": 1, "fail_at": 10})

        assert self._run_cli(database, rules_file, "--fail-on", "warning") == 2

    def test_a_fail_tier_finding_fails_the_default_gate(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        tmp_path: Path,
    ) -> None:
        database = make_sqlite_db("tl_cli_fail.db", SEED)
        rules_file = self._write_rules(tmp_path, {"warn_at": 1, "fail_at": 3})

        assert self._run_cli(database, rules_file) == 1


class TestTheCriticalTier:
    """The third rung (parity DQT-03): ``critical_at`` / ``critical_percent_at``.

    Reaching the critical bound reports at ``"critical"`` severity -- above
    the rule's own severity, because a rung the author placed above fail is
    an escalation decision, not a description of the rule. Two-tier ladders
    are untouched: every test above this class predates the third rung and
    must keep passing unchanged.
    """

    def test_reaching_the_critical_bound_escalates_to_critical(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """3 NULLs of 10 rows reach a critical bound of 3."""
        rule = _not_null_rule(thresholds={"warn_at": 1, "fail_at": 2, "critical_at": 3})
        issues, _ = _run(make_sqlite_db, "tl_crit.db", [rule])

        assert len(issues) == 1
        assert issues[0].severity == "critical"
        assert issues[0].evidence["threshold_tier"] == "critical"
        assert "critical 3" in issues[0].message

    def test_a_count_below_the_critical_bound_keeps_the_lower_tier(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        rule = _not_null_rule(thresholds={"warn_at": 1, "fail_at": 2, "critical_at": 8})
        issues, _ = _run(make_sqlite_db, "tl_crit_lower.db", [rule])

        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert issues[0].evidence["threshold_tier"] == "fail"

    def test_below_every_bound_produces_nothing(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        rule = _not_null_rule(thresholds={"warn_at": 4, "fail_at": 5, "critical_at": 6})
        issues, _ = _run(make_sqlite_db, "tl_crit_none.db", [rule])

        assert issues == []

    def test_the_critical_percent_bound_is_inclusive(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """3 of 10 rows is exactly 30% -- the bound is reached."""
        rule = _not_null_rule(
            thresholds={
                "warn_percent_at": 10,
                "fail_percent_at": 20,
                "critical_percent_at": 30,
            }
        )
        issues, _ = _run(make_sqlite_db, "tl_crit_pct.db", [rule])

        assert len(issues) == 1
        assert issues[0].severity == "critical"
        assert issues[0].evidence["threshold_tier"] == "critical"


class TestTheCriticalBoundsAreValidated:
    """The model refuses the same shapes the two-tier bounds always
    refused, plus the inversions the third rung makes possible."""

    def test_a_critical_bound_that_is_a_boolean_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            RuleThresholds(warn_at=1, critical_at=True)

    def test_a_negative_critical_bound_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            RuleThresholds(critical_at=-1)

    def test_a_critical_bound_below_fail_is_an_inverted_ladder(self) -> None:
        with pytest.raises(ValidationError):
            RuleThresholds(fail_at=5, critical_at=3)

    def test_a_critical_bound_below_warn_is_an_inverted_ladder(self) -> None:
        with pytest.raises(ValidationError):
            RuleThresholds(warn_at=6, critical_at=3)

    def test_a_critical_percent_below_fail_percent_is_inverted(self) -> None:
        with pytest.raises(ValidationError):
            RuleThresholds(fail_percent_at=20, critical_percent_at=10)

    def test_a_critical_only_ladder_is_allowed(self) -> None:
        assert RuleThresholds(critical_at=5).critical_at == 5
