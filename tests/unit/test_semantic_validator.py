"""Semantic validation of rule files — duplicates and conflicts (Phase 1.5d).

The engine refuses a rule whose parameters cannot describe a runnable check,
and it refuses an unsupported key by name. What no layer caught until now is
the rule file that is *individually* fine but *together* wrong: two rules
checking the same thing under two names, two names claiming one verdict, or
two ranges on one column that no value can ever satisfy. dqx calls this a
semantic validator; the roadmap called it an independent minor. It is one.

The contract the tests below hold:

- **Advisory, never blocking.** A finding is a named warning, not a refusal:
  the run proceeds and the exit code is the data's verdict, not the
  validator's opinion. Overlap that looks like a mistake may be a decision.
- **A closed set of detections.** Duplicate rule names (the run summary and
  issue attribution key on the name, so two rules sharing one merge their
  verdicts), duplicate rules (same expression, scope and parameters — a
  second verdict for the same evidence), and conflicting ranges (two ranges
  on one column whose intersection is empty, so every row fails at least
  one). Nothing else is judged.
- **The engine's refusals are not re-judged.** A RANGE with no bounds is a
  compile-time refusal with a named message; the validator skips it rather
  than second-guessing a layer that already says so.
- **Filters change the population.** Two ranges with a filter on either side
  are not analysed for overlap: the comparison would be about subsets the
  validator cannot see.
- **Pure.** No database, no dialect, no I/O — the findings are a function of
  the rule list alone.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from dqt.common.models import RuleConfig, RuleScope
from dqt.semantic import SemanticFinding, validate_rules


def _rule(
    name: str,
    expression: str,
    *,
    table: str = "people",
    column: str | None = None,
    schema: str | None = None,
    params: dict[str, Any] | None = None,
    filter_spec: dict[str, Any] | None = None,
    enabled: bool = True,
    dimension: str = "completeness",
    severity: str = "error",
) -> RuleConfig:
    """Build one rule for the validator.

    Args:
        name: The rule's name.
        expression: The rule expression.
        table: Table pattern.
        column: Column pattern, or None.
        schema: Schema pattern, or None.
        params: Expression parameters.
        filter_spec: The row filter, as a dict, or None.
        enabled: Whether the rule is enabled.
        dimension: A closed-set dimension.
        severity: The rule's severity.

    Returns:
        The rule.

    Example:
        rule = _rule("nn_email", "NOT NULL", column="email")
    """
    kwargs: dict[str, Any] = {
        "name": name,
        "dimension": dimension,
        "severity": severity,
        "scope": RuleScope(schema_pattern=schema, table_pattern=table, column_pattern=column),
        "expression": expression,
        "params": params if params is not None else {},
        "enabled": enabled,
    }
    if filter_spec is not None:
        kwargs["filter"] = filter_spec
    return RuleConfig(**kwargs)


def _kinds(findings: list[SemanticFinding]) -> list[str]:
    """The finding kinds, in order.

    Args:
        findings: What ``validate_rules`` returned.

    Returns:
        The ``kind`` of each finding.

    Example:
        assert _kinds(validate_rules(rules)) == ["duplicate_rule"]
    """
    return [finding.kind for finding in findings]


class TestDuplicateRuleNames:
    """One name, two rules: the run summary cannot tell them apart."""

    def test_two_rules_sharing_a_name_are_flagged(self) -> None:
        findings = validate_rules(
            [
                _rule("emails_present", "NOT NULL", column="email"),
                _rule("emails_present", "NOT NULL", column="age"),
            ]
        )
        assert _kinds(findings) == ["duplicate_rule_name"]
        assert findings[0].rule_names == ("emails_present", "emails_present")
        assert "emails_present" in findings[0].message

    def test_a_disabled_rule_sharing_a_name_is_still_flagged(self) -> None:
        """The summary names disabled rules too — the ambiguity survives."""
        findings = validate_rules(
            [
                _rule("emails_present", "NOT NULL", column="email"),
                _rule("emails_present", "NOT NULL", column="age", enabled=False),
            ]
        )
        assert _kinds(findings) == ["duplicate_rule_name"]

    def test_distinct_names_are_clean(self) -> None:
        findings = validate_rules([_rule("a", "NOT NULL", column="email"), _rule("b", "NOT NULL")])
        assert findings == []


class TestDuplicateRules:
    """Same expression, scope and parameters: a second verdict, same evidence."""

    def test_identical_rules_are_flagged(self) -> None:
        findings = validate_rules(
            [
                _rule("nn_email", "NOT NULL", column="email"),
                _rule("nn_email_copy", "NOT NULL", column="email"),
            ]
        )
        assert _kinds(findings) == ["duplicate_rule"]
        assert findings[0].rule_names == ("nn_email", "nn_email_copy")

    def test_scope_case_does_not_hide_a_duplicate(self) -> None:
        """Scope matching is case-insensitive, so EMAIL and email are one scope."""
        findings = validate_rules(
            [
                _rule("a", "NOT NULL", column="email"),
                _rule("b", "NOT NULL", column="EMAIL"),
            ]
        )
        assert _kinds(findings) == ["duplicate_rule"]

    def test_different_parameters_are_not_duplicates(self) -> None:
        """Different bounds are a different check, not a duplicate."""
        findings = validate_rules(
            [
                _rule("young", "RANGE", column="age", params={"min": 0, "max": 10}),
                _rule("older", "RANGE", column="age", params={"min": 0, "max": 20}),
            ]
        )
        assert findings == []

    def test_a_disabled_duplicate_is_not_flagged(self) -> None:
        """``enabled: false`` is a recorded decision; the rule does not run."""
        findings = validate_rules(
            [
                _rule("nn_email", "NOT NULL", column="email"),
                _rule("nn_email_off", "NOT NULL", column="email", enabled=False),
            ]
        )
        assert findings == []

    def test_same_check_under_a_different_dimension_is_still_a_duplicate(self) -> None:
        """The evidence is identical whatever label the file gives it."""
        findings = validate_rules(
            [
                _rule("a", "NOT NULL", column="email", dimension="completeness"),
                _rule("b", "NOT NULL", column="email", dimension="validity"),
            ]
        )
        assert _kinds(findings) == ["duplicate_rule"]

    def test_different_expressions_on_one_column_are_not_duplicates(self) -> None:
        findings = validate_rules(
            [
                _rule("a", "NOT NULL", column="email"),
                _rule("b", "UNIQUE", column="email", params={}),
            ]
        )
        assert findings == []


class TestConflictingRanges:
    """Two ranges whose intersection is empty: every row fails at least one."""

    def test_disjoint_ranges_cannot_both_pass(self) -> None:
        findings = validate_rules(
            [
                _rule(
                    "low",
                    "RANGE",
                    column="age",
                    dimension="validity",
                    params={"min": 0, "max": 10},
                ),
                _rule(
                    "high",
                    "RANGE",
                    column="age",
                    dimension="validity",
                    params={"min": 20, "max": 30},
                ),
            ]
        )
        assert _kinds(findings) == ["conflicting_range"]
        assert findings[0].rule_names == ("low", "high")

    def test_overlapping_ranges_do_not_conflict(self) -> None:
        findings = validate_rules(
            [
                _rule("a", "RANGE", column="age", params={"min": 0, "max": 10}),
                _rule("b", "RANGE", column="age", params={"min": 5, "max": 20}),
            ]
        )
        assert findings == []

    def test_touching_bounds_do_not_conflict(self) -> None:
        """Bounds are inclusive: the value 10 satisfies both ranges."""
        findings = validate_rules(
            [
                _rule("a", "RANGE", column="age", params={"min": 0, "max": 10}),
                _rule("b", "RANGE", column="age", params={"min": 10, "max": 20}),
            ]
        )
        assert findings == []

    def test_one_sided_disjoint_ranges_conflict(self) -> None:
        """[30, ∞) and (-∞, 10] share no value."""
        findings = validate_rules(
            [
                _rule("at_least", "RANGE", column="age", params={"min": 30}),
                _rule("at_most", "RANGE", column="age", params={"max": 10}),
            ]
        )
        assert _kinds(findings) == ["conflicting_range"]

    def test_one_sided_overlapping_ranges_do_not(self) -> None:
        findings = validate_rules(
            [
                _rule("at_least", "RANGE", column="age", params={"min": 0}),
                _rule("at_most", "RANGE", column="age", params={"max": 10}),
            ]
        )
        assert findings == []

    def test_a_filtered_range_is_not_analysed(self) -> None:
        """A filter changes the population; the overlap question is about subsets."""
        findings = validate_rules(
            [
                _rule(
                    "a",
                    "RANGE",
                    column="age",
                    params={"min": 0, "max": 10},
                    filter_spec={"column": "status", "op": "equals", "value": "paid"},
                ),
                _rule("b", "RANGE", column="age", params={"min": 20, "max": 30}),
            ]
        )
        assert findings == []

    def test_different_columns_do_not_conflict(self) -> None:
        findings = validate_rules(
            [
                _rule("a", "RANGE", column="age", params={"min": 0, "max": 10}),
                _rule("b", "RANGE", column="email", params={"min": 20, "max": 30}),
            ]
        )
        assert findings == []

    def test_a_malformed_range_is_left_to_the_engine(self) -> None:
        """RANGE with no bounds is a compile-time refusal; not re-judged here."""
        findings = validate_rules(
            [
                _rule("a", "RANGE", column="age", params={}),
                _rule("b", "RANGE", column="age", params={"min": 20, "max": 30}),
            ]
        )
        assert findings == []

    def test_scope_case_does_not_hide_a_conflict(self) -> None:
        findings = validate_rules(
            [
                _rule("a", "RANGE", table="PEOPLE", column="AGE", params={"min": 0, "max": 10}),
                _rule("b", "RANGE", table="people", column="age", params={"min": 20, "max": 30}),
            ]
        )
        assert _kinds(findings) == ["conflicting_range"]

    def test_a_filtered_second_rule_is_not_a_pair(self) -> None:
        """The pair's own guard: a filter on the second side drops the pair.

        The caller already skips a filtered *first*; this pins the second-side
        guard, so the analysis stays symmetric no matter which order the rules
        are written in.
        """
        findings = validate_rules(
            [
                _rule("a", "RANGE", column="age", params={"min": 0, "max": 10}),
                _rule(
                    "b",
                    "RANGE",
                    column="age",
                    params={"min": 20, "max": 30},
                    filter_spec={"column": "status", "op": "equals", "value": "paid"},
                ),
            ]
        )
        assert findings == []

    def test_a_second_rule_without_bounds_is_not_a_pair(self) -> None:
        """The pair's other guard: an unbounded second rule stays silent.

        The malformed-range test above puts the boundless rule first, where
        the caller drops it; this puts it second, where the pair function's
        own bounds check is the one that must answer.
        """
        findings = validate_rules(
            [
                _rule("a", "RANGE", column="age", params={"min": 0, "max": 10}),
                _rule("b", "RANGE", column="age", params={}),
            ]
        )
        assert findings == []


class TestPurityAndOrder:
    """The findings are a function of the rule list, in a stable order."""

    def test_an_empty_list_is_clean(self) -> None:
        assert validate_rules([]) == []

    def test_findings_come_in_detection_order(self) -> None:
        findings = validate_rules(
            [
                _rule("dup", "NOT NULL", column="email"),
                _rule("dup", "NOT NULL", column="age"),
                _rule("low", "RANGE", column="age", params={"min": 0, "max": 10}),
                _rule("high", "RANGE", column="age", params={"min": 20, "max": 30}),
            ]
        )
        assert _kinds(findings) == ["duplicate_rule_name", "conflicting_range"]


SEED = """
    CREATE TABLE people (id INTEGER PRIMARY KEY, email TEXT, age INTEGER);
    INSERT INTO people (id, email, age) VALUES
        (1, 'a@x', 30),
        (2, NULL, 40);
"""


class TestTheCheckCliNamesWhatItFound:
    """The gate command prints the findings; the exit code stays the data's."""

    def test_a_duplicate_named_file_warns_on_stderr(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from dqt import cli

        db_file = make_sqlite_db("sem-dup.db", SEED)
        rules_file = tmp_path / "rules.json"
        rules_file.write_text(
            json.dumps(
                {
                    "rules": [
                        {
                            "name": "same_name",
                            "dimension": "completeness",
                            "severity": "error",
                            "scope": {"table_pattern": "people", "column_pattern": "email"},
                            "expression": "NOT NULL",
                            "params": {},
                        },
                        {
                            "name": "same_name",
                            "dimension": "completeness",
                            "severity": "error",
                            "scope": {"table_pattern": "people", "column_pattern": "age"},
                            "expression": "NOT NULL",
                            "params": {},
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(
            "sys.argv",
            ["dqt", "check", "--dsn", f"sqlite:///{db_file}", "--rules", str(rules_file)],
        )
        with pytest.raises(SystemExit) as raised:
            cli.main()

        # The data's verdict, not the validator's: one NULL email, error rule.
        assert raised.value.code == 1
        printed = capsys.readouterr().err
        assert "semantic" in printed
        assert "duplicate_rule_name" in printed

    def test_a_clean_file_prints_no_semantic_warning(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from dqt import cli

        db_file = make_sqlite_db("sem-clean.db", SEED)
        rules_file = tmp_path / "rules.json"
        rules_file.write_text(
            json.dumps(
                {
                    "rules": [
                        {
                            "name": "ages_present",
                            "dimension": "completeness",
                            "severity": "error",
                            "scope": {"table_pattern": "people", "column_pattern": "age"},
                            "expression": "NOT NULL",
                            "params": {},
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(
            "sys.argv",
            ["dqt", "check", "--dsn", f"sqlite:///{db_file}", "--rules", str(rules_file)],
        )
        with pytest.raises(SystemExit):
            cli.main()

        printed = capsys.readouterr().err
        assert "semantic" not in printed
