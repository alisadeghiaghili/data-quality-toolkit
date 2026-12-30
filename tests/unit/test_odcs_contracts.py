"""The ODCS v3 contract converter (parity task DQT-07).

``dqt.contracts`` converts between the Open Data Contract Standard (v3)
and DQT's ``list[RuleConfig]`` — stdlib + the existing YAML loader only.
The supported quality checks are the seven DQT expressions can carry:
``not_null``, ``unique``, ``range``, ``regex``, ``freshness``,
``row_count``, ``schema_spec``.

The honesty rule is the task's own: an unsupported ODCS check (a
custom-SQL check, most dangerously) is refused **loudly by name** rather
than silently dropped — the NEW-Q pattern. The same rule governs export:
a DQT rule the check shapes cannot express (coded sentinels, MONOTONIC,
SCHEMA_MATCH) refuses export loudly instead of losing its meaning in a
round-trip.

The ODCS field names follow the standard's quality-check vocabulary as
far as DQT's converter reads them; the round-trip test is the contract —
``RuleConfig -> export -> import -> RuleConfig`` must be equal for every
expressible rule.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from dqt.common.models import RuleConfig, RuleScope, RuleThresholds
from dqt.contracts import export_odcs_contract, import_odcs_contract

#: A hand-written ODCS v3 contract covering every supported check.
CONTRACT: dict[str, Any] = {
    "dataContract": {
        "name": "orders-contract",
        "version": "1.0.0",
        "schemas": [
            {
                "name": "orders",
                "fields": [
                    {"name": "id", "physicalType": "INTEGER", "required": True},
                    {"name": "email", "physicalType": "TEXT"},
                    {"name": "amount", "physicalType": "REAL"},
                ],
                "quality": [
                    {"type": "not_null", "column": "email"},
                    {"type": "unique", "column": "email"},
                    {"type": "range", "column": "amount", "min": 0, "max": 1000},
                    {"type": "regex", "column": "email", "pattern": "^[^@]+@"},
                    {
                        "type": "freshness",
                        "column": "updated_at",
                        "maxAge": {"amount": 1, "unit": "day"},
                    },
                    {"type": "row_count", "min": 1, "max": 100000},
                    {
                        "type": "schema_spec",
                        "expectedColumns": {"id": {"type": "INTEGER"}},
                        "allowExtraColumns": True,
                    },
                ],
            },
        ],
    },
}


def _wrap(quality: list[dict[str, Any]], table: str = "orders") -> dict[str, Any]:
    """Wrap quality checks in a minimal ODCS v3 envelope.

    Args:
        quality: The check dicts under test.
        table: The schema name.

    Returns:
        A contract dict with one schema carrying *quality*.

    Example:
        contract = _wrap([{"type": "not_null", "column": "email"}])
    """
    return {
        "dataContract": {
            "name": "test-contract",
            "schemas": [{"name": table, "quality": quality}],
        }
    }


class TestImportConvertsEverySupportedCheck:
    """Each ODCS check becomes the RuleConfig its DQT expression expects."""

    def test_every_supported_check_converts(self) -> None:
        rules = import_odcs_contract(CONTRACT)

        assert len(rules) == 7
        by_expression = {rule.expression: rule for rule in rules}

        not_null = by_expression["NOT NULL"]
        assert not_null.name == "orders_email_not_null"
        assert not_null.dimension == "completeness"
        assert not_null.severity == "error"
        assert not_null.scope == RuleScope(table_pattern="orders", column_pattern="email")
        assert not_null.params == {}

        unique = by_expression["UNIQUE"]
        assert unique.name == "orders_email_unique"
        assert unique.dimension == "uniqueness"
        assert unique.scope == RuleScope(table_pattern="orders", column_pattern="email")

        range_rule = by_expression["RANGE"]
        assert range_rule.name == "orders_amount_range"
        assert range_rule.dimension == "validity"
        assert range_rule.params == {"min": 0, "max": 1000}

        regex_rule = by_expression["REGEX"]
        assert regex_rule.name == "orders_email_regex"
        assert regex_rule.dimension == "validity"
        assert regex_rule.params == {"pattern": "^[^@]+@"}

        freshness = by_expression["FRESHNESS"]
        assert freshness.name == "orders_updated_at_freshness"
        assert freshness.dimension == "timeliness"
        assert freshness.scope == RuleScope(table_pattern="orders")
        assert freshness.params == {"column": "updated_at", "max_age": 1, "unit": "day"}

        row_count = by_expression["ROW_COUNT"]
        assert row_count.name == "orders_row_count"
        assert row_count.dimension == "completeness"
        assert row_count.scope == RuleScope(table_pattern="orders")
        assert row_count.params == {"min": 1, "max": 100000}

        spec = by_expression["SCHEMA_SPEC"]
        assert spec.name == "orders_schema_spec"
        assert spec.dimension == "consistency"
        assert spec.scope == RuleScope(table_pattern="orders")
        assert spec.params == {
            "expected_columns": {"id": {"type": "INTEGER"}},
            "allow_extra_columns": True,
        }

    def test_explicit_name_dimension_severity_win_over_the_defaults(self) -> None:
        contract = _wrap(
            [
                {
                    "type": "not_null",
                    "column": "email",
                    "name": "my_rule",
                    "dimension": "validity",
                    "severity": "warning",
                }
            ]
        )
        rules = import_odcs_contract(contract)

        assert rules[0].name == "my_rule"
        assert rules[0].dimension == "validity"
        assert rules[0].severity == "warning"

    def test_fields_are_read_but_not_consumed(self) -> None:
        """The schema's field list is metadata DQT's rules do not need;
        SCHEMA_SPEC carries its own expected columns."""
        rules = import_odcs_contract(CONTRACT)

        assert len(rules) == 7

    def test_import_reads_a_yaml_file(self, tmp_path: Path) -> None:
        path = tmp_path / "contract.yaml"
        path.write_text(yaml.safe_dump(CONTRACT), encoding="utf-8")

        from_file = import_odcs_contract(path)
        from_dict = import_odcs_contract(CONTRACT)

        assert from_file == from_dict


class TestRoundTrip:
    """RuleConfig -> export -> import must be the same RuleConfig."""

    @pytest.mark.parametrize(
        "rule",
        [
            RuleConfig(
                name="nn_email",
                dimension="completeness",
                severity="error",
                scope=RuleScope(table_pattern="orders", column_pattern="email"),
                expression="NOT NULL",
                params={},
            ),
            RuleConfig(
                name="u_email",
                dimension="uniqueness",
                severity="error",
                scope=RuleScope(table_pattern="orders", column_pattern="email"),
                expression="UNIQUE",
                params={},
            ),
            RuleConfig(
                name="r_amount",
                dimension="validity",
                severity="warning",
                scope=RuleScope(table_pattern="orders", column_pattern="amount"),
                expression="RANGE",
                params={"min": 0, "max": 1000},
                thresholds=RuleThresholds(warn_at=1, fail_at=10, critical_at=50),
            ),
            RuleConfig(
                name="re_email",
                dimension="validity",
                severity="error",
                scope=RuleScope(table_pattern="orders", column_pattern="email"),
                expression="REGEX",
                params={"pattern": "^[^@]+@"},
            ),
            RuleConfig(
                name="f_updated",
                dimension="timeliness",
                severity="error",
                scope=RuleScope(table_pattern="orders"),
                expression="FRESHNESS",
                params={"column": "updated_at", "max_age": 1, "unit": "day"},
            ),
            RuleConfig(
                name="rc_orders",
                dimension="completeness",
                severity="error",
                scope=RuleScope(table_pattern="orders"),
                expression="ROW_COUNT",
                params={"min": 1, "max": 100000},
            ),
            RuleConfig(
                name="spec_orders",
                dimension="consistency",
                severity="error",
                scope=RuleScope(table_pattern="orders"),
                expression="SCHEMA_SPEC",
                params={
                    "expected_columns": {"id": {"type": "INTEGER"}},
                    "allow_extra_columns": True,
                },
            ),
            RuleConfig(
                name="disabled_nn",
                dimension="completeness",
                severity="error",
                scope=RuleScope(table_pattern="orders", column_pattern="email"),
                expression="NOT NULL",
                params={},
                enabled=False,
            ),
        ],
    )
    def test_a_rule_survives_the_round_trip(self, rule: RuleConfig) -> None:
        contract = export_odcs_contract([rule])
        restored = import_odcs_contract(contract)

        assert restored == [rule]

    def test_the_round_trip_survives_yaml(self) -> None:
        rule = RuleConfig(
            name="nn_email",
            dimension="completeness",
            severity="error",
            scope=RuleScope(table_pattern="orders", column_pattern="email"),
            expression="NOT NULL",
            params={},
            thresholds=RuleThresholds(warn_at=1, fail_at=10),
        )
        dumped = yaml.safe_load(yaml.safe_dump(export_odcs_contract([rule])))
        restored = import_odcs_contract(dumped)

        assert restored == [rule]

    def test_the_contract_envelope_names_the_export(self) -> None:
        contract = export_odcs_contract(
            [
                RuleConfig(
                    name="nn",
                    dimension="completeness",
                    severity="error",
                    scope=RuleScope(table_pattern="orders", column_pattern="email"),
                    expression="NOT NULL",
                    params={},
                )
            ],
            name="my-contract",
        )

        assert contract["dataContract"]["name"] == "my-contract"


class TestUnconvertibleChecksAreRefusedLoudly:
    """The NEW-Q rule: a check DQT cannot carry is refused by name, never
    dropped silently."""

    @pytest.mark.parametrize(
        "check_type",
        ["custom_sql", "row_count_diff", "distribution", "", None],
    )
    def test_an_unknown_check_type_is_refused_by_name(self, check_type: Any) -> None:
        contract = _wrap([{"type": check_type, "column": "email"}])

        with pytest.raises(ValueError, match="not convertible"):
            import_odcs_contract(contract)

    def test_a_custom_sql_check_names_itself_in_the_refusal(self) -> None:
        contract = _wrap([{"type": "custom_sql", "sql": "SELECT 1"}])

        with pytest.raises(ValueError, match="custom_sql"):
            import_odcs_contract(contract)

    def test_the_refusal_lists_the_supported_checks(self) -> None:
        contract = _wrap([{"type": "custom_sql"}])

        with pytest.raises(ValueError, match="not_null"):
            import_odcs_contract(contract)

    @pytest.mark.parametrize(
        "quality",
        [
            [{"column": "email"}],  # no type
            [{"type": "not_null"}],  # no column
            [{"type": "range", "column": "a"}],  # no bounds at all
            [{"type": "regex", "column": "a"}],  # no pattern
            [{"type": "freshness", "column": "a"}],  # no maxAge
            [{"type": "freshness", "column": "a", "maxAge": {"amount": 1, "unit": "week"}}],
            [{"type": "schema_spec"}],  # no expectedColumns
        ],
    )
    def test_a_check_missing_its_required_fields_is_refused(self, quality: list) -> None:
        with pytest.raises(ValueError):
            import_odcs_contract(_wrap(quality))


class TestMalformedContractsAreRefused:
    """A contract that is not a contract fails loudly at the envelope."""

    @pytest.mark.parametrize(
        "contract",
        [
            {},
            {"dataContract": {}},
            {"dataContract": {"schemas": []}},
            {"dataContract": {"schemas": {}}},
            {"dataContract": {"schemas": [{"name": "t"}]}},
            {"dataContract": {"schemas": [{"name": "t", "quality": {}}]}},
            {"dataContract": {"schemas": ["orders"]}},
        ],
    )
    def test_a_malformed_envelope_is_refused(self, contract: dict) -> None:
        with pytest.raises(ValueError):
            import_odcs_contract(contract)

    def test_a_missing_file_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises((ValueError, OSError)):
            import_odcs_contract(tmp_path / "nope.yaml")


class TestExportRefusesUnexpressibleRules:
    """A DQT rule the check shapes cannot carry refuses export by name."""

    def _rule(self, expression: str, params: dict[str, Any]) -> RuleConfig:
        return RuleConfig(
            name="r",
            dimension="validity",
            severity="error",
            scope=RuleScope(table_pattern="orders", column_pattern="email"),
            expression=expression,
            params=params,
        )

    def test_coded_sentinels_refuse_export(self) -> None:
        rule = self._rule("NOT NULL", {"sentinels": ["N/A"]})

        with pytest.raises(ValueError, match="sentinels"):
            export_odcs_contract([rule])

    @pytest.mark.parametrize(
        "expression",
        ["MONOTONIC", "SCHEMA_MATCH", "AGGREGATE_RANGE", "COLUMN_ORDER", "STRING_LENGTH"],
    )
    def test_expressions_outside_the_supported_set_refuse_export(self, expression: str) -> None:
        rule = self._rule(expression, {})

        with pytest.raises(ValueError, match="not expressible"):
            export_odcs_contract([rule])
