"""
dqt.semantic
============

Semantic validation of a rule file — the duplicates and conflicts no single
rule can see (parity Phase 1.5d, the dqx ``ChecksSemanticValidator`` idea).

The rules engine refuses a rule whose parameters cannot describe a runnable
check, and it refuses an unsupported key by name. Neither layer can see the
rule file that is *individually* fine but *together* wrong:

* two rules checking the same thing under two names — a second verdict for
  the same evidence;
* two rules sharing one name — the run summary and issue attribution key on
  the name, so their verdicts would merge;
* two ranges on one column whose intersection is empty — no value can ever
  satisfy both, so every row fails at least one of them.

:func:`validate_rules` looks for exactly those three shapes and nothing
else. The findings are **advisory**: ``dqt check`` names them on stderr and
the run proceeds, because overlap that looks like a mistake may be a
decision the rule file recorded. A finding never changes an exit code.

Not to be confused with *semantic typing* (:mod:`dqt.classification` and
:mod:`dqt.sql.semantic_typing`), which classifies what a column holds. This
module judges what a rule file means.

Example::

    from dqt.common.config_loader import load_rules
    from dqt.semantic import validate_rules

    rules = load_rules("rules.yaml")
    for finding in validate_rules(rules):
        print(finding.kind, finding.message)
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from dqt.common.models import RuleConfig

__all__ = ["SemanticFinding", "validate_rules"]


@dataclass(frozen=True, slots=True)
class SemanticFinding:
    """One thing the rule file says that deserves a second look.

    Attributes:
        kind: Which detection fired — ``"duplicate_rule_name"``,
            ``"duplicate_rule"`` or ``"conflicting_range"``. A closed set:
            the validator judges nothing else.
        message: What was found and what to do about it, naming the rules
            involved. Written for a person reading stderr, not for a parser.
        rule_names: The names of the rules the finding is about, in the
            order the pairs were found.

    Example:
        finding = SemanticFinding(
            kind="duplicate_rule",
            message="two rules check the same thing",
            rule_names=("a", "b"),
        )
        assert finding.kind == "duplicate_rule"
    """

    kind: str
    message: str
    rule_names: tuple[str, ...]


def _normalized_scope_key(rule: RuleConfig) -> tuple[str, str | None, str | None, str | None]:
    """The rule's check identity with the casing the engine ignores removed.

    Scope matching is case-insensitive (``fnmatch`` on lowered patterns), so
    ``EMAIL`` and ``email`` name one scope; the expression keyword is matched
    after strip-and-upper for the same reason.

    Args:
        rule: The rule to normalize.

    Returns:
        The normalized ``(expression, schema, table, column)`` key.

    Example:
        key = _normalized_scope_key(rule)
        assert key[0] == "NOT NULL"
    """
    scope = rule.scope
    schema, table, column = scope.schema_pattern, scope.table_pattern, scope.column_pattern
    return (
        rule.expression.strip().upper(),
        schema.lower() if schema is not None else None,
        table.lower() if table is not None else None,
        column.lower() if column is not None else None,
    )


def _bounds(rule: RuleConfig) -> tuple[float, float] | None:
    """The range a RANGE rule passes, as an inclusive interval, or None.

    A one-sided rule is a half-infinite interval: ``min`` alone is
    ``[min, +inf)``, ``max`` alone is ``(-inf, max]``. A rule with neither
    bound — or a bound that is not a number — is malformed; the engine
    refuses it by name at compile time, so the validator returns None and
    leaves that refusal to the layer that already makes it.

    Args:
        rule: The rule to read.

    Returns:
        ``(low, high)`` inclusive bounds, or None when the rule is not a
        well-formed two- or one-sided range.

    Example:
        interval = _bounds(range_rule)
        assert interval == (0.0, 10.0)
    """
    minimum = rule.params.get("min")
    maximum = rule.params.get("max")
    if minimum is None and maximum is None:
        return None
    for value in (minimum, maximum):
        if value is not None and not isinstance(value, int | float):
            return None
    low = float(minimum) if minimum is not None else float("-inf")
    high = float(maximum) if maximum is not None else float("inf")
    return low, high


def _duplicate_key(rule: RuleConfig) -> tuple[Any, ...]:
    """Everything two rules must share to be the same check.

    Name, dimension, severity and ``enabled`` are deliberately absent: a
    different label on identical evidence is still identical evidence, and
    ``enabled`` is handled by the caller (a disabled rule does not run, so
    it cannot duplicate a run). Parameters, thresholds and the filter are
    part of the check: different bounds, tiers or populations are different
    checks, not duplicates.

    Args:
        rule: The rule to key.

    Returns:
        The hashable-by-equality identity key.

    Example:
        key = _duplicate_key(rule)
        assert _duplicate_key(other) == key
    """
    return (
        _normalized_scope_key(rule),
        tuple(sorted(rule.params.items())),
        rule.thresholds,
        rule.filter,
    )


def _duplicate_name_findings(rules: Sequence[RuleConfig]) -> list[SemanticFinding]:
    """Find rule names shared by more than one rule, enabled or not.

    Split out of :func:`validate_rules` so each detection is its own function
    and the validator reads as the ordered list it is (S3776). The run summary
    names disabled rules too (with zero targets), so two rules sharing one name
    merge their verdicts whatever their enabled flags say.

    Args:
        rules: The loaded rules, in file order.

    Returns:
        One finding per duplicated name, in first-duplicated order.

    Example:
        findings = _duplicate_name_findings(rules)
    """
    findings: list[SemanticFinding] = []
    name_counts: dict[str, int] = {}
    for rule in rules:
        name_counts[rule.name] = name_counts.get(rule.name, 0) + 1
    for name, count in name_counts.items():
        if count > 1:
            findings.append(
                SemanticFinding(
                    kind="duplicate_rule_name",
                    message=(
                        f"Rule name {name!r} is used by {count} rules. Run summaries and "
                        "issue attribution key on the name, so their verdicts would "
                        "merge. Rename one of them."
                    ),
                    rule_names=(name, name),
                )
            )
    return findings


def _duplicate_rule_findings(active: Sequence[RuleConfig]) -> list[SemanticFinding]:
    """Find enabled rules that check the same thing.

    Split out of :func:`validate_rules` (S3776). Same check identity —
    expression, scope and parameters — means the second rule adds a second
    verdict for the same evidence.

    Args:
        active: The enabled rules, in file order.

    Returns:
        One finding per duplicate pair, in first-found order.

    Example:
        findings = _duplicate_rule_findings(active)
    """
    findings: list[SemanticFinding] = []
    for i, first in enumerate(active):
        for second in active[i + 1 :]:
            if _duplicate_key(first) == _duplicate_key(second):
                findings.append(
                    SemanticFinding(
                        kind="duplicate_rule",
                        message=(
                            f"Rules {first.name!r} and {second.name!r} check the same "
                            "thing: same expression, scope and parameters. The second "
                            "adds a second verdict for the same evidence. Remove one, "
                            "or make one differ deliberately."
                        ),
                        rule_names=(first.name, second.name),
                    )
                )
    return findings


def _conflicting_range_findings(active: Sequence[RuleConfig]) -> list[SemanticFinding]:
    """Find enabled RANGE rules over one scope whose ranges cannot both pass.

    Split out of :func:`validate_rules` (S3776). Two enabled RANGE rules over
    one scope whose intersection is empty mean every row fails at least one of
    them. A filter on either side changes the population the overlap question
    is about, so filtered rules are not analysed.

    Args:
        active: The enabled rules, in file order.

    Returns:
        One finding per conflicting pair, in first-found order.

    Example:
        findings = _conflicting_range_findings(active)
    """
    findings: list[SemanticFinding] = []
    ranges = [rule for rule in active if rule.expression.strip().upper() == "RANGE"]
    for i, first in enumerate(ranges):
        first_interval = _bounds(first)
        if first_interval is None or first.filter is not None:
            continue
        for second in ranges[i + 1 :]:
            finding = _conflicting_range_pair(first, second, first_interval)
            if finding is not None:
                findings.append(finding)
    return findings


def _conflicting_range_pair(
    first: RuleConfig, second: RuleConfig, first_interval: tuple[float, float]
) -> SemanticFinding | None:
    """Return the conflicting-range finding for one rule pair, or ``None``.

    Extracted from :func:`_conflicting_range_findings` to keep that function's
    cognitive complexity within bounds (S3776). Both rules are RANGE, so their
    normalized keys differ only in scope: equal keys mean equal scope. Two
    same-scope RANGE rules conflict when their intervals do not overlap --
    every row then fails at least one of them. A filtered rule is skipped,
    because its filter changes the population the overlap question is about.

    Args:
        first: The outer rule of the pair, already known to be unfiltered.
        second: The inner rule of the pair.
        first_interval: ``first``'s resolved bounds, computed once by the caller.

    Returns:
        The :class:`SemanticFinding` when the pair's ranges cannot both pass,
        otherwise ``None``.

    Example:
        finding = _conflicting_range_pair(first, second, first_interval)
    """
    if _normalized_scope_key(first) != _normalized_scope_key(second):
        return None
    if second.filter is not None:
        return None
    second_interval = _bounds(second)
    if second_interval is None:
        return None
    low = max(first_interval[0], second_interval[0])
    high = min(first_interval[1], second_interval[1])
    if low > high:
        scope = first.scope
        where = scope.column_pattern or scope.table_pattern or "the table"
        return SemanticFinding(
            kind="conflicting_range",
            message=(
                f"Rules {first.name!r} and {second.name!r} cannot both "
                f"pass: their ranges on '{where}' do not overlap, so "
                "every row fails at least one of them. Merge them into "
                "one range, or check a set of allowed values "
                "(REFERENCE) instead."
            ),
            rule_names=(first.name, second.name),
        )
    return None


def validate_rules(rules: Sequence[RuleConfig]) -> list[SemanticFinding]:
    """Find what a rule file says that deserves a second look.

    Pure: no database, no dialect, no I/O — the findings are a function of
    the rule list alone, in a stable order (duplicate names first, then
    duplicate rules, then conflicting ranges, each in first-found order).

    Args:
        rules: The loaded rules, in file order.

    Returns:
        One :class:`SemanticFinding` per detection; empty when the file is
        individually sound and together consistent.

    Example:
        findings = validate_rules(load_rules("rules.yaml"))
        assert all(f.kind in {"duplicate_rule_name", "duplicate_rule", "conflicting_range"}
                   for f in findings)
    """
    findings: list[SemanticFinding] = []
    findings.extend(_duplicate_name_findings(rules))
    active = [rule for rule in rules if rule.enabled]
    findings.extend(_duplicate_rule_findings(active))
    findings.extend(_conflicting_range_findings(active))
    return findings
