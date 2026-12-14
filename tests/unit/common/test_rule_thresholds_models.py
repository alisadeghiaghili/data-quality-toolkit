"""The threshold model and the rule-level config keys (Phase 1.5a).

``RuleThresholds`` is the two-tier verdict ladder: ``warn_at``/``fail_at``
for counts, ``warn_percent_at``/``fail_percent_at`` for percentages of the
population the check evaluates. The model refuses the shapes that would
make a ladder meaningless or ambiguous — an empty ladder, two bounds on one
tier, a negative bound, a boolean bound, an inverted same-kind ladder — at
config-load time, so a malformed file exits 3 instead of discovering its
problem one target at a time.

What the model deliberately does NOT refuse: a ladder mixing kinds across
tiers (``fail_at`` a count and ``warn_percent_at`` a percent). Cross-kind
inversion depends on the row count, which the model cannot see; the engine
resolves it at runtime with fail taking precedence, and that precedence is
tested in the engine's suite.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from dqt.common.models import RuleConfig, RuleScope, RuleThresholds


class TestTheLadderShapes:
    """Every shape the config layer accepts or refuses."""

    def test_a_count_ladder_parses(self) -> None:
        thresholds = RuleThresholds(warn_at=1, fail_at=10)
        assert thresholds.warn_at == 1
        assert thresholds.fail_at == 10

    def test_a_percent_ladder_parses(self) -> None:
        thresholds = RuleThresholds(warn_percent_at=0.5, fail_percent_at=2.0)
        assert thresholds.warn_percent_at == 0.5

    def test_warn_only_and_fail_only_parse(self) -> None:
        """Both one-sided ladders are legitimate: warn-only softens a rule
        into a warning, fail-only silences everything below the fail bound
        — the noise-reduction case that motivates the feature."""
        assert RuleThresholds(warn_at=5).fail_at is None
        assert RuleThresholds(fail_at=50).warn_at is None

    def test_a_mixed_kind_ladder_parses(self) -> None:
        """Cross-kind bounds cannot be compared at config time (the
        percent's denominator is the row count); the engine gives fail
        precedence at runtime. Refusing it here would refuse a valid file."""
        thresholds = RuleThresholds(fail_at=50, warn_percent_at=0.5)
        assert thresholds.fail_at == 50
        assert thresholds.warn_percent_at == 0.5

    def test_an_empty_ladder_is_refused(self) -> None:
        """A thresholds block with no bound in it says nothing, and an
        empty ladder that silently means "never fire" is the silent-drop
        pattern this repo refuses."""
        with pytest.raises(ValidationError, match="at least one"):
            RuleThresholds()

    def test_two_bounds_on_one_tier_are_refused(self) -> None:
        with pytest.raises(ValidationError, match="exactly one"):
            RuleThresholds(warn_at=1, warn_percent_at=0.5)

    def test_a_negative_bound_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="negative"):
            RuleThresholds(warn_at=-1)

    def test_a_boolean_bound_is_refused(self) -> None:
        """True is not a quantity — the same refusal the params validator
        makes for RANGE bounds, for the same reason."""
        with pytest.raises(ValidationError):
            RuleThresholds(warn_at=True)  # type: ignore[arg-type]

    def test_an_inverted_count_ladder_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="below"):
            RuleThresholds(warn_at=10, fail_at=1)

    def test_an_inverted_percent_ladder_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="below"):
            RuleThresholds(warn_percent_at=2.0, fail_percent_at=0.5)

    def test_an_unknown_key_is_refused(self) -> None:
        """extra="forbid": a typo'd bound is a bound DQT never read."""
        with pytest.raises(ValidationError):
            RuleThresholds(warn_aty=1)  # type: ignore[call-arg]


class TestTheRuleLevelKeys:
    """``thresholds`` and ``enabled`` on RuleConfig, and their defaults."""

    def _rule(self, **overrides: object) -> RuleConfig:
        base: dict[str, object] = {
            "name": "not_null_email",
            "dimension": "completeness",
            "severity": "error",
            "scope": RuleScope(table_pattern="customers", column_pattern="email"),
            "expression": "NOT NULL",
        }
        base.update(overrides)
        return RuleConfig(**base)  # type: ignore[arg-type]

    def test_thresholds_and_enabled_default_to_off_and_on(self) -> None:
        """The defaults are the freeze: a rule file written before the keys
        exist parses unchanged and behaves identically — no ladder, rule
        runs."""
        rule = self._rule()
        assert rule.thresholds is None
        assert rule.enabled is True

    def test_a_rule_with_a_ladder_parses(self) -> None:
        rule = self._rule(thresholds={"warn_at": 1, "fail_at": 10})
        assert rule.thresholds is not None
        assert rule.thresholds.warn_at == 1
        assert rule.thresholds.fail_at == 10

    def test_a_disabled_rule_parses(self) -> None:
        rule = self._rule(enabled=False)
        assert rule.enabled is False

    def test_an_unknown_rule_key_is_still_refused(self) -> None:
        with pytest.raises(ValidationError):
            self._rule(threhsolds={"warn_at": 1})  # type: ignore[call-arg]
