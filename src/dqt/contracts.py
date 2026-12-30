"""ODCS v3 contract conversion: the boundary between a data contract and
DQT's rule engine.

The Open Data Contract Standard describes a dataset's quality expectations
in a portable document. ``import_odcs_contract`` reads one (a YAML/JSON
file path or an already-parsed dict) and returns the ``list[RuleConfig]``
that carries the same expectations; ``export_odcs_contract`` writes the
other direction. Stdlib plus the existing YAML loader only — no new
dependency for a boundary feature.

**The supported checks are the seven DQT expressions can carry:**
``not_null``, ``unique``, ``range``, ``regex``, ``freshness``,
``row_count``, ``schema_spec``. Everything else is refused **loudly by
name**: a custom-SQL ODCS check has no DQT expression, and silently
dropping it would hand the caller a contract that looks converted and is
not — the NEW-Q pattern this repo refuses. Export carries the same rule
in the other direction: a DQT rule the check shapes cannot express
(coded sentinels, ``MONOTONIC``, ``SCHEMA_MATCH``, …) refuses export
loudly instead of losing its meaning in a round-trip.

The ODCS field names follow the standard's quality-check vocabulary as
far as DQT's converter reads them; ``tests/unit/test_odcs_contracts.py``
is the contract — a rule that survives ``RuleConfig -> export -> import``
unchanged is the acceptance test for every expressible shape.

Example:
    rules = import_odcs_contract("contract.yaml")
    contract = export_odcs_contract(rules, name="warehouse")
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

from dqt.common.models import DQDimension, IssueSeverity, RuleConfig, RuleScope, RuleThresholds

#: The quality checks DQT can carry, and the DQT expression each becomes.
_SUPPORTED_CHECKS: dict[str, str] = {
    "not_null": "NOT NULL",
    "unique": "UNIQUE",
    "range": "RANGE",
    "regex": "REGEX",
    "freshness": "FRESHNESS",
    "row_count": "ROW_COUNT",
    "schema_spec": "SCHEMA_SPEC",
}

#: The DQT expression each supported check converts back from, for export.
_EXPRESSION_TO_CHECK: dict[str, str] = {
    expression: check_type for check_type, expression in _SUPPORTED_CHECKS.items()
}

#: The dimension each check type implies when the contract does not name
#: one. The mapping is DQT's reading of the check's intent, documented
#: here rather than hidden: a not-null check is a completeness question,
#: a unique check a uniqueness one, range/regex validity, freshness
#: timeliness, row_count volume-completeness, and a schema spec the
#: consistency of the shape against its declaration.
_CHECK_DIMENSIONS: dict[str, str] = {
    "not_null": "completeness",
    "unique": "uniqueness",
    "range": "validity",
    "regex": "validity",
    "freshness": "timeliness",
    "row_count": "completeness",
    "schema_spec": "consistency",
}

#: The checks that name a column; the rest are table-scoped.
_COLUMN_CHECKS = frozenset({"not_null", "unique", "range", "regex", "freshness"})

#: FRESHNESS units DQT's closed set accepts.
_FRESHNESS_UNITS = ("minute", "hour", "day")

#: The camelCase ODCS keys for each RuleThresholds attribute.
_THRESHOLD_KEYS: tuple[tuple[str, str], ...] = (
    ("warn_at", "warnAt"),
    ("fail_at", "failAt"),
    ("critical_at", "criticalAt"),
    ("warn_percent_at", "warnPercentAt"),
    ("fail_percent_at", "failPercentAt"),
    ("critical_percent_at", "criticalPercentAt"),
)


def import_odcs_contract(source: str | Path | dict[str, Any]) -> list[RuleConfig]:
    """Convert an ODCS v3 contract into DQT rules.

    Args:
        source: A path to a YAML/JSON contract file, or an already-parsed
            contract dict.

    Returns:
        The ``list[RuleConfig]`` carrying the contract's quality checks,
        in schema order then check order. Names are the check's ``name``
        when it carries one, else ``<table>[_<column>]_<check_type>``;
        dimensions follow :data:`_CHECK_DIMENSIONS` unless the check
        names one; severity defaults to ``"error"``.

    Raises:
        ValueError: If the document is not an ODCS mapping with a
            non-empty ``dataContract.schemas``, or a check's type is not
            in the supported set, or a check is missing a required field.
            The refusal names the offending type — a custom-SQL check is
            never silently dropped.

    Example:
        rules = import_odcs_contract("contract.yaml")
    """
    data = _load(source)
    contract = data.get("dataContract")
    if not isinstance(contract, dict):
        raise ValueError("The ODCS document has no dataContract object.")
    schemas = contract.get("schemas")
    if not isinstance(schemas, list) or not schemas:
        raise ValueError("dataContract.schemas must be a non-empty list.")
    rules: list[RuleConfig] = []
    for position, schema in enumerate(schemas):
        if not isinstance(schema, dict):
            raise ValueError(f"dataContract.schemas[{position}] must be an object.")
        table = schema.get("name")
        if not isinstance(table, str) or not table:
            raise ValueError(f"dataContract.schemas[{position}].name must be a non-empty string.")
        quality = schema.get("quality")
        if not isinstance(quality, list):
            raise ValueError(f"Schema '{table}' has no quality list; nothing to convert.")
        for index, check in enumerate(quality):
            rules.append(_check_to_rule(check, table, position, index))
    return rules


def export_odcs_contract(rules: list[RuleConfig], *, name: str = "dqt-export") -> dict[str, Any]:
    """Convert DQT rules into an ODCS v3 contract dict.

    Args:
        rules: The rules to export. They are grouped by their scope's
            ``table_pattern``, which becomes the schema name (a glob
            pattern exports as written — the contract is a proposal, and
            the round-trip preserves what was written).
        name: The contract's ``dataContract.name``.

    Returns:
        A dict, YAML-serialisable as-is, carrying one schema per table
        and one quality check per rule.

    Raises:
        ValueError: If a rule's expression is not in the supported set,
            or its params carry something the check shapes cannot express
            (coded sentinels). The refusal names the rule — silently
            dropping it would be the NEW-Q pattern.

    Example:
        contract = export_odcs_contract(rules, name="warehouse")
    """
    schemas: dict[str, list[dict[str, Any]]] = {}
    for rule in rules:
        table = rule.scope.table_pattern
        if not table:
            raise ValueError(
                f"Rule '{rule.name}' has no table_pattern to export under; "
                "every exported rule must scope to a table."
            )
        schemas.setdefault(table, []).append(_rule_to_check(rule))
    return {
        "dataContract": {
            "name": name,
            "schemas": [{"name": table, "quality": checks} for table, checks in schemas.items()],
        }
    }


def _load(source: str | Path | dict[str, Any]) -> dict[str, Any]:
    """Read *source* into a dict, via YAML when it is a file.

    Args:
        source: A path, or an already-parsed dict.

    Returns:
        The parsed document.

    Raises:
        ValueError: If the file does not contain a mapping.

    Example:
        data = _load({"dataContract": {}})
    """
    if isinstance(source, dict):
        return source
    path = Path(source)
    try:
        import yaml
    except ImportError as exc:
        raise ValueError(
            "PyYAML is required to load YAML contract files. Install it with: pip install pyyaml"
        ) from exc
    raw = path.read_text(encoding="utf-8")
    data = yaml.safe_load(raw)
    if not isinstance(data, dict):
        raise ValueError(f"The contract file {path} does not contain an ODCS mapping.")
    return data


def _check_to_rule(check: Any, table: str, position: int, index: int) -> RuleConfig:
    """Convert one ODCS quality check into a RuleConfig.

    Args:
        check: The check dict.
        table: The owning schema's name.
        position: The schema's index, for error messages.
        index: The check's index, for error messages.

    Returns:
        The validated rule.

    Raises:
        ValueError: If the check is not an object, its type is not
            supported, or it lacks a required field for its type.

    Example:
        rule = _check_to_rule({"type": "not_null", "column": "email"}, "orders", 0, 0)
    """
    where = f"dataContract.schemas[{position}].quality[{index}]"
    if not isinstance(check, dict):
        raise ValueError(f"{where} must be an object.")
    check_type = check.get("type")
    if not isinstance(check_type, str) or check_type not in _SUPPORTED_CHECKS:
        raise ValueError(
            f"{where}: ODCS check type {check_type!r} is not convertible: DQT supports "
            f"{', '.join(sorted(_SUPPORTED_CHECKS))}; a custom-SQL check has no DQT "
            "expression, and silently dropping it is the NEW-Q pattern."
        )
    scope, params = _check_scope_and_params(check, table, check_type, where)
    name = check.get("name")
    if not isinstance(name, str) or not name:
        column = check.get("column")
        if check_type in _COLUMN_CHECKS and isinstance(column, str) and column:
            name = f"{table}_{column}_{check_type}"
        else:
            name = f"{table}_{check_type}"
    # The values come from an untrusted contract; RuleConfig's pydantic
    # validators are the runtime gate (an out-of-set dimension or severity
    # raises there), so the casts tell mypy what the validators enforce.
    dimension = cast(DQDimension, check.get("dimension") or _CHECK_DIMENSIONS[check_type])
    severity = cast(IssueSeverity, check.get("severity") or "error")
    enabled = check.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError(f"{where}: enabled must be a boolean, got {enabled!r}.")
    return RuleConfig(
        name=name,
        dimension=dimension,
        severity=severity,
        scope=scope,
        expression=_SUPPORTED_CHECKS[check_type],
        params=params,
        thresholds=_thresholds_from_check(check, where),
        enabled=enabled,
    )


def _check_scope_and_params(
    check: dict[str, Any], table: str, check_type: str, where: str
) -> tuple[RuleScope, dict[str, Any]]:
    """Build the rule scope and params one check type implies.

    Args:
        check: The check dict (its required fields validated here).
        table: The owning schema's name.
        check_type: The supported check type.
        where: The error-message location.

    Returns:
        The scope and the params dict.

    Raises:
        ValueError: If a required field is missing or of the wrong type.

    Example:
        scope, params = _check_scope_and_params(
            {"type": "not_null", "column": "email"}, "orders", "not_null", "q[0]"
        )
    """
    column = check.get("column")
    if check_type in _COLUMN_CHECKS and (not isinstance(column, str) or not column):
        raise ValueError(f"{where}: the {check_type} check requires a column name.")
    if check_type in ("not_null", "unique"):
        return RuleScope(table_pattern=table, column_pattern=column), {}
    if check_type == "range":
        minimum = check.get("min")
        maximum = check.get("max")
        if minimum is None and maximum is None:
            raise ValueError(
                f"{where}: a range check requires at least one of min / max — "
                "a range with no bound is not a range."
            )
        params: dict[str, Any] = {}
        if minimum is not None:
            params["min"] = minimum
        if maximum is not None:
            params["max"] = maximum
        return RuleScope(table_pattern=table, column_pattern=column), params
    if check_type == "regex":
        pattern = check.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            raise ValueError(f"{where}: a regex check requires a pattern string.")
        return (
            RuleScope(table_pattern=table, column_pattern=column),
            {"pattern": pattern},
        )
    if check_type == "freshness":
        max_age = check.get("maxAge")
        if not isinstance(max_age, dict):
            raise ValueError(f"{where}: a freshness check requires maxAge {{amount, unit}}.")
        amount = max_age.get("amount")
        unit = max_age.get("unit")
        if isinstance(amount, bool) or not isinstance(amount, int | float) or amount < 0:
            raise ValueError(f"{where}: maxAge.amount must be a number >= 0, got {amount!r}.")
        if unit not in _FRESHNESS_UNITS:
            raise ValueError(
                f"{where}: maxAge.unit must be one of {', '.join(_FRESHNESS_UNITS)}, got {unit!r}."
            )
        return (
            RuleScope(table_pattern=table),
            {"column": column, "max_age": amount, "unit": unit},
        )
    if check_type == "row_count":
        minimum = check.get("min")
        maximum = check.get("max")
        if minimum is None and maximum is None:
            raise ValueError(f"{where}: a row_count check requires at least one of min / max.")
        params = {}
        if minimum is not None:
            params["min"] = minimum
        if maximum is not None:
            params["max"] = maximum
        return RuleScope(table_pattern=table), params
    # schema_spec
    expected = check.get("expectedColumns")
    if not isinstance(expected, dict) or not expected:
        raise ValueError(
            f"{where}: a schema_spec check requires a non-empty expectedColumns object."
        )
    allow_extra = check.get("allowExtraColumns", False)
    if not isinstance(allow_extra, bool):
        raise ValueError(
            f"{where}: allowExtraColumns must be a boolean (or absent), got {allow_extra!r}."
        )
    return (
        RuleScope(table_pattern=table),
        {"expected_columns": expected, "allow_extra_columns": allow_extra},
    )


def _thresholds_from_check(check: dict[str, Any], where: str) -> RuleThresholds | None:
    """Read an optional thresholds block from a check.

    Args:
        check: The check dict.
        where: The error-message location.

    Returns:
        The ladder, or None when the check carries none.

    Raises:
        ValueError: If the block is not an object, or RuleThresholds
            refuses its shape (empty, two bounds on one tier, inverted).

    Example:
        ladder = _thresholds_from_check({"thresholds": {"warnAt": 1}}, "q[0]")
    """
    raw = check.get("thresholds")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: thresholds must be an object, got {raw!r}.")
    fields: dict[str, Any] = {}
    for attribute, key in _THRESHOLD_KEYS:
        if key in raw:
            fields[attribute] = raw[key]
    unknown = set(raw) - {key for _, key in _THRESHOLD_KEYS}
    if unknown:
        raise ValueError(
            f"{where}: thresholds has unknown key(s) {sorted(unknown)}; the "
            f"accepted keys are {[key for _, key in _THRESHOLD_KEYS]}."
        )
    return RuleThresholds(**fields)


def _rule_to_check(rule: RuleConfig) -> dict[str, Any]:
    """Convert one RuleConfig into an ODCS quality check.

    Args:
        rule: The rule to export.

    Returns:
        The check dict, carrying the rule's name, dimension and severity
        so the round-trip preserves them.

    Raises:
        ValueError: If the expression is not exportable, or the params
            carry something the check shapes cannot express.

    Example:
        check = _rule_to_check(not_null_rule)
        assert check["type"] == "not_null"
    """
    expression = rule.expression.strip().upper()
    if expression not in _EXPRESSION_TO_CHECK:
        raise ValueError(
            f"Rule '{rule.name}' ({expression}) is not expressible as an ODCS "
            f"check: DQT exports "
            f"{', '.join(sorted(_EXPRESSION_TO_CHECK.values()))}; silently "
            "dropping the rule would be the NEW-Q pattern."
        )
    check_type = _EXPRESSION_TO_CHECK[expression]
    base: dict[str, Any] = {
        "name": rule.name,
        "dimension": rule.dimension,
        "severity": rule.severity,
    }
    if not rule.enabled:
        base["enabled"] = False
    if rule.thresholds is not None:
        base["thresholds"] = _thresholds_to_check(rule.thresholds)
    column = rule.scope.column_pattern
    params = rule.params

    if check_type == "not_null":
        if "sentinels" in params:
            raise ValueError(
                f"Rule '{rule.name}': coded sentinels are not expressible as an "
                "ODCS not_null check — the check shape has no slot for them, and "
                "silently dropping them is the NEW-Q pattern."
            )
        return {"type": "not_null", "column": column, **base}
    if check_type == "unique":
        return {"type": "unique", "column": column, **base}
    if check_type == "range":
        check: dict[str, Any] = {"type": "range", "column": column}
        if params.get("min") is not None:
            check["min"] = params["min"]
        if params.get("max") is not None:
            check["max"] = params["max"]
        return {**check, **base}
    if check_type == "regex":
        return {"type": "regex", "column": column, "pattern": params.get("pattern"), **base}
    if check_type == "freshness":
        return {
            "type": "freshness",
            "column": params.get("column"),
            "maxAge": {"amount": params.get("max_age"), "unit": params.get("unit")},
            **base,
        }
    if check_type == "row_count":
        row_check: dict[str, Any] = {"type": "row_count"}
        if params.get("min") is not None:
            row_check["min"] = params["min"]
        if params.get("max") is not None:
            row_check["max"] = params["max"]
        return {**row_check, **base}
    return {
        "type": "schema_spec",
        "expectedColumns": params.get("expected_columns"),
        "allowExtraColumns": params.get("allow_extra_columns", False),
        **base,
    }


def _thresholds_to_check(thresholds: RuleThresholds) -> dict[str, Any]:
    """Render a RuleThresholds in the ODCS camelCase shape.

    Args:
        thresholds: The ladder to render.

    Returns:
        The dict, with only the bounds the ladder actually sets.

    Example:
        rendered = _thresholds_to_check(RuleThresholds(warn_at=1))
        assert rendered == {"warnAt": 1}
    """
    rendered: dict[str, Any] = {}
    for attribute, key in _THRESHOLD_KEYS:
        value = getattr(thresholds, attribute)
        if value is not None:
            rendered[key] = value
    return rendered


__all__ = ["export_odcs_contract", "import_odcs_contract"]
