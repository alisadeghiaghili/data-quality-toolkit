"""The config file a user writes is part of the frozen API (`v1.0`).

`docs/PROPOSAL-v1.0-roadmap.md` §1 says the compatibility promise covers more
than the export list: it covers the CLI's flags and exit codes, and **the
config-file schema `dqt` accepts**. That last one had nothing checking it.

It is the surface a user touches most and the one they can least easily
change. A Python caller who hits a renamed keyword argument sees a
`TypeError` at the call site; a DBA whose `connection.yaml` stopped being
accepted sees a run fail at 3am with a validation error about a file they
wrote months ago and have not opened since.

So the accepted keys are written out here by hand, exactly as
``tests/unit/test_public_api_surface.py`` writes out `dqt.__all__` and for
the same reason: a test that derives its expectation from the thing under
test cannot detect a change in it.

**Asserted by equality.** A *new* key is as much a decision as a removed one.
Adding one is cheap and reversing it after a release is not, so it should be
a line in this file rather than a side effect of adding a field.
"""

from __future__ import annotations

import pytest

from dqt.common.models import (
    ActionConfig,
    AnomalyConfig,
    ClassificationConfig,
    ConnectionConfig,
    DQPipelineConfig,
    MissingnessConfig,
    MonitoringConfig,
    ProfilingConfig,
    RuleConfig,
    RuleFilter,
    RuleScope,
    RuleThresholds,
    SamplingConfig,
    TimelinessConfig,
)

#: Every key DQT accepts in a config file, by the model that reads it.
#:
#: Copied here deliberately rather than read from the models.
FROZEN_CONFIG_SCHEMA: dict[str, set[str]] = {
    "ConnectionConfig": {"id", "dsn", "read_only", "ssl"},
    "DQPipelineConfig": {
        "connection_id",
        "include_schemas",
        "exclude_schemas",
        "include_tables",
        "exclude_tables",
        "sampling",
        # Added 2026-09-07 for F1 and F10. Both are additive and optional --
        # a config file written before them parses unchanged and behaves
        # identically, which is what makes them a minor rather than a break.
        "profiling",
        "classification",
        # Added 2026-09-07 for F3. Optional, so a config written before it
        # parses unchanged -- and its absence is meaningful rather than a
        # missing default: without it DQT measures data age but declines to
        # call it stale.
        "timeliness",
        # Added 2026-09-07 for F8. Optional, and its absence is meaningful:
        # without it DQT records how far each metric moved but declines to
        # call any of it a problem.
        "monitoring",
        # Added 2026-12-30 for the statistical anomaly engine (parity
        # DQT-14). Optional and None by default -- a config written before
        # the key parses unchanged and runs identically, which is what makes
        # it a minor rather than a break.
        "anomaly",
        # Added 2026-09-07 for F11. Optional and off by default, because it
        # costs a second scan of every table on top of profiling's.
        "missingness",
        "metric_thresholds",
        "rule_files",
        # Added 2026-12-13 for the alerts layer (competitive parity Phase
        # 1.1). Optional and empty by default -- a config written before
        # the key exists parses unchanged and fires nothing, which is what
        # makes it a minor rather than a break.
        "actions",
        # Added 2026-12-29 for the change gate. Optional and off by default
        # -- a config written before it parses unchanged and profiles every
        # run, which is what makes it a minor rather than a break.
        "only_if_changed",
        "change_probe_column",
        # Added 2026-12-30 for cross-connection reconciliation (parity
        # DQT-09). Optional and empty by default -- a config written before
        # it parses unchanged and reconciles within one connection, which is
        # what makes it a minor rather than a break. The model enforces that
        # every named secondary connection is read-only.
        "reference_connections",
    },
    "SamplingConfig": {"strategy", "limit", "seed"},
    # Added 2026-12-30 for format-pattern mining (parity DQT-11) and
    # dependency discovery (parity DQT-12). Optional and off by default --
    # neither rides the single aggregate query (extract_patterns samples
    # bounded values; discover_dependencies scans column pairs), so a config
    # written before them parses unchanged and profiles as before, which is
    # what makes them a minor rather than a break.
    "ProfilingConfig": {
        "distinct_counts",
        "approximate_distinct",
        "extract_patterns",
        "discover_dependencies",
        "max_fd_columns",
    },
    "ClassificationConfig": {
        "enabled",
        "sample_size",
        # Added 2026-09-07 for F3: it decides when a column is confidently
        # typed, and therefore when its remainder counts as invalid.
        "minimum_match_ratio",
        "persian_normalization",
    },
    "TimelinessConfig": {"max_age_days"},
    "MonitoringConfig": {"max_score_drop"},
    # Added 2026-12-30 for the statistical anomaly engine (parity DQT-14).
    # strategy is required (the choice is a judgement, not a default); the
    # rest default to the documented band (z/mad/ewma), the honesty silence
    # threshold, and fall_only -- the direction that never alerts on cleaner
    # data for scores in [0, 1].
    "AnomalyConfig": {
        "strategy",
        "k",
        "tolerance",
        "alpha",
        "window_size",
        "min_history_runs",
        "direction",
    },
    "MissingnessConfig": {"enabled", "top_patterns"},
    "RuleConfig": {
        "name",
        "dimension",
        "severity",
        "scope",
        "expression",
        "params",
        # Added 2026-12-14 for the threshold ladder (competitive parity
        # Phase 1.5a). Both optional: a rule file written before them parses
        # unchanged and behaves identically -- no ladder, rule runs -- which
        # is what makes them a minor rather than a break.
        "thresholds",
        "enabled",
        # Added 2026-12-14 for the row filter (competitive parity Phase
        # 1.5b). Optional: a rule file written before it parses unchanged and
        # sees every row, which is what makes it a minor rather than a break.
        "filter",
        # Added 2026-12-30 for segmented checks (parity DQT-08). Optional and
        # empty by default -- a rule file written before it parses unchanged
        # and runs unsegmented, which is what makes it a minor rather than a
        # break. The model bounds it (non-empty strings, at most four
        # columns); the engine bounds it further (count-based expressions
        # only, columns checked against the target table).
        "group_by",
    },
    "RuleScope": {"schema_pattern", "table_pattern", "column_pattern"},
    # Added 2026-12-14 with the threshold ladder; the third rung
    # (critical_at / critical_percent_at) joined 2026-12-30 for parity
    # DQT-03. All six bounds optional; the model refuses an empty ladder,
    # two bounds on one tier, and an inverted same-kind ladder, so every
    # accepted shape is a real ladder. Two-tier configs parse unchanged.
    "RuleThresholds": {
        "warn_at",
        "fail_at",
        "critical_at",
        "warn_percent_at",
        "fail_percent_at",
        "critical_percent_at",
    },
    # Added 2026-12-14 with the row filter. The operator set is closed in
    # the model (RuleFilterOp): a rule file narrows rows, it does not write
    # SQL.
    "RuleFilter": {"column", "op", "value"},
    # Added 2026-12-13 with the alerts layer. `type` is a discriminant for
    # delivery mechanisms; only "webhook" exists today.
    # cooldown_seconds and group_by_dimension joined 2026-12-30 for parity
    # DQT-13: alert suppression is durable store state, so both default to
    # the pre-DQT-13 behavior (never suppress, one alert per action) and a
    # config written before them parses unchanged.
    "ActionConfig": {
        "type",
        "name",
        "url",
        "on",
        "timeout_seconds",
        "cooldown_seconds",
        "group_by_dimension",
    },
}

_MODELS = {
    "ProfilingConfig": ProfilingConfig,
    "ClassificationConfig": ClassificationConfig,
    "TimelinessConfig": TimelinessConfig,
    "MonitoringConfig": MonitoringConfig,
    "AnomalyConfig": AnomalyConfig,
    "MissingnessConfig": MissingnessConfig,
    "ActionConfig": ActionConfig,
    "ConnectionConfig": ConnectionConfig,
    "DQPipelineConfig": DQPipelineConfig,
    "SamplingConfig": SamplingConfig,
    "RuleConfig": RuleConfig,
    "RuleScope": RuleScope,
    "RuleThresholds": RuleThresholds,
    "RuleFilter": RuleFilter,
}


class TestTheAcceptedKeysAreExactlyWhatIsPromised:
    """A config that worked on 1.0 works on every 1.x."""

    @pytest.mark.parametrize("model_name", sorted(FROZEN_CONFIG_SCHEMA))
    def test_the_model_accepts_exactly_the_frozen_keys(self, model_name: str) -> None:
        """Equality, so an addition is as visible as a removal.

        The failure message names the difference in both directions, because
        "the schema changed" without saying how is a message that sends
        someone to read a diff.
        """
        actual = set(_MODELS[model_name].model_fields)
        expected = FROZEN_CONFIG_SCHEMA[model_name]

        assert actual == expected, (
            f"{model_name}: added {sorted(actual - expected)}, removed {sorted(expected - actual)}"
        )

    def test_every_frozen_model_is_covered(self) -> None:
        """The list of models is itself part of the promise.

        A new config model could be added and documented and never appear
        here, which would freeze four shapes and leave the fifth free to
        move.
        """
        assert set(_MODELS) == set(FROZEN_CONFIG_SCHEMA)


class TestAnUnknownKeyIsRefusedRatherThanIgnored:
    """A typo in a config file must not pass as a default."""

    def test_a_misspelled_key_is_an_error(self) -> None:
        """An ignored key is a config that says something DQT never read.

        pydantic ignores unknown keys by default, so ``exclude_tabels`` parses
        cleanly and DQT profiles every table the author meant to skip --
        including, on a production database, the one they were most careful
        to name.

        ``read_only`` is the reassuring case rather than the representative
        one: its default is already ``True``, so misspelling it fails safe.
        Every other key fails in the direction of doing more than was asked.
        """
        with pytest.raises(Exception, match="exclude_tabels|extra"):
            DQPipelineConfig(connection_id="c", exclude_tabels=["secrets"])  # type: ignore[call-arg]

    def test_a_correct_config_is_accepted(self) -> None:
        """The control: the refusal above is about the typo, not about strictness."""
        config = ConnectionConfig(id="c", dsn="sqlite:///x.db", read_only=True)

        assert config.read_only is True


class TestTheDefaultsAreFrozenToo:
    """A default is what a config that omits a key means."""

    def test_a_connection_is_read_only_unless_it_says_otherwise(self) -> None:
        """The single most consequential default in DQT.

        Flipping it would turn every existing config that omits the key into
        one that permits writes -- a breaking change that no signature
        records and no import error announces.
        """
        assert ConnectionConfig(id="c", dsn="sqlite:///x.db").read_only is True

    def test_sampling_is_off_unless_asked_for(self) -> None:
        """A run that silently sampled would report a partial answer as whole."""
        assert DQPipelineConfig(connection_id="c").sampling is None

    def test_nothing_is_included_or_excluded_by_default(self) -> None:
        """Omitting the filters means "the whole database", not "nothing"."""
        config = DQPipelineConfig(connection_id="c")

        assert config.include_tables is None
        assert config.exclude_tables is None
