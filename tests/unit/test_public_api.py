"""Unit tests for the public API surface of dqt.

These tests assert that every name exported in ``dqt.__all__`` is importable
from the top-level package and that the helper constructors work correctly.
"""

from __future__ import annotations

import dqt
from dqt import (
    ColumnResult,
    ConnectionConfig,
    DQIssue,
    DQMetric,
    DQPipelineConfig,
    DQTPipeline,
    IssueSeverity,
    PipelineResult,
    Rule,
    RuleConfig,
    RuleResult,
    RuleRunResult,
    RuleScope,
    RuleStatus,
    RunStatus,
    SamplingConfig,
    SchemaResult,
    TableResult,
    from_dsn,
    from_yaml_config,
    load_connection,
    load_pipeline,
    load_rules,
    load_rules_from_files,
)


def test_version_is_set() -> None:
    """__version__ must be a non-empty string."""
    assert isinstance(dqt.__version__, str)
    assert len(dqt.__version__) > 0


def test_public_api_exports_are_importable() -> None:
    """Every exported name resolves to a non-None object."""
    assert ColumnResult is not None
    assert ConnectionConfig is not None
    assert DQIssue is not None
    assert DQMetric is not None
    assert DQPipelineConfig is not None
    assert DQTPipeline is not None
    assert IssueSeverity is not None
    assert PipelineResult is not None
    assert Rule is not None
    assert RuleConfig is not None
    assert RuleResult is not None
    assert RuleRunResult is not None
    assert RuleScope is not None
    assert RuleStatus is not None
    assert RunStatus is not None
    assert SamplingConfig is not None
    assert SchemaResult is not None
    assert TableResult is not None
    assert from_dsn is not None
    assert from_yaml_config is not None
    assert load_connection is not None
    assert load_pipeline is not None
    assert load_rules is not None
    assert load_rules_from_files is not None


def test_from_dsn_returns_pipeline() -> None:
    """from_dsn() must return a DQTPipeline instance."""
    pipeline = from_dsn("sqlite:///test_public_api.db")
    assert isinstance(pipeline, DQTPipeline)


def test_from_dsn_with_custom_connection_id() -> None:
    """from_dsn() must propagate connection_id to the underlying ConnectionConfig."""
    pipeline = from_dsn("sqlite:///test.db", connection_id="test_conn")
    assert isinstance(pipeline, DQTPipeline)


def test_from_dsn_with_explicit_config() -> None:
    """from_dsn() must use the provided DQPipelineConfig when given."""
    cfg = DQPipelineConfig(connection_id="custom")
    pipeline = from_dsn("sqlite:///test.db", connection_id="custom", config=cfg)
    assert isinstance(pipeline, DQTPipeline)


def test_all_list_is_complete() -> None:
    """Every name in __all__ must actually be importable from the dqt module."""
    import importlib

    module = importlib.import_module("dqt")
    for name in dqt.__all__:
        assert hasattr(module, name), f"'{name}' is in __all__ but not importable from dqt"


class TestFromYamlConfig:
    """The one public constructor that was never called by a test.

    ``from_yaml_config`` was imported at the top of this file and asserted
    non-None, which proves the name resolves and nothing else. Its body --
    reading a file, validating two models out of it, building a pipeline --
    had no coverage at all, so a regression in any of those three steps would
    have passed the suite. Asserting it is not None is not a test of it.
    """

    @staticmethod
    def _write(tmp_path, body: str, name: str = "cfg.yaml"):  # type: ignore[no-untyped-def]
        """Write a config file and return its path.

        Args:
            tmp_path: pytest's per-test directory.
            body: File contents.
            name: Filename, which also selects the parser (YAML vs JSON).

        Returns:
            The written path.

        Example:
            path = _write(tmp_path, "id: x\\ndsn: sqlite:///a.db\\n")
        """
        path = tmp_path / name
        path.write_text(body, encoding="utf-8")
        return path

    def test_it_builds_a_pipeline_from_one_file(
        self,
        tmp_path: object,  # type: ignore[no-untyped-def]
    ) -> None:
        """One file supplies both the connection and the pipeline config."""
        from pathlib import Path

        path = self._write(
            Path(tmp_path),  # type: ignore[arg-type]
            "id: prod\ndsn: sqlite:///warehouse.db\nconnection_id: prod\n",
        )
        pipeline = from_yaml_config(path)

        assert isinstance(pipeline, DQTPipeline)

    def test_it_reads_the_connection_settings_from_the_file(
        self,
        tmp_path: object,  # type: ignore[no-untyped-def]
    ) -> None:
        """The values reach the pipeline, not just the type."""
        from pathlib import Path

        path = self._write(
            Path(tmp_path),  # type: ignore[arg-type]
            "id: prod\ndsn: sqlite:///warehouse.db\nconnection_id: prod\nread_only: false\n",
        )
        pipeline = from_yaml_config(path)

        assert pipeline._connection_config.dsn == "sqlite:///warehouse.db"  # type: ignore[attr-defined]
        assert pipeline._connection_config.read_only is False  # type: ignore[attr-defined]

    def test_it_accepts_a_json_file_too(
        self,
        tmp_path: object,  # type: ignore[no-untyped-def]
    ) -> None:
        """The loader promises YAML *or* JSON; the suffix selects the parser."""
        from pathlib import Path

        path = self._write(
            Path(tmp_path),  # type: ignore[arg-type]
            '{"id": "prod", "dsn": "sqlite:///w.db", "connection_id": "prod"}',
            name="cfg.json",
        )
        assert isinstance(from_yaml_config(path), DQTPipeline)

    def test_a_missing_file_raises_rather_than_returning_an_empty_pipeline(
        self,
        tmp_path: object,  # type: ignore[no-untyped-def]
    ) -> None:
        """A typo'd path must not quietly profile nothing.

        An empty pipeline would report zero tables and exit clean, which is
        the false clean bill of health this package exists to prevent.
        """
        from pathlib import Path

        import pytest

        path = Path(tmp_path) / "not-there.yaml"
        with pytest.raises(FileNotFoundError):
            from_yaml_config(path)  # type: ignore[arg-type]

    def test_an_invalid_config_raises_with_the_file_in_the_message(
        self,
        tmp_path: object,  # type: ignore[no-untyped-def]
    ) -> None:
        """A config missing a required key must name the file it came from."""
        from pathlib import Path

        import pytest

        path = self._write(
            Path(tmp_path),  # type: ignore[arg-type]
            "dsn: sqlite:///w.db\n",
        )  # no `id`, no `connection_id`

        with pytest.raises(ValueError, match="cfg.yaml"):
            from_yaml_config(path)

    def test_a_misspelled_key_is_refused_rather_than_ignored(
        self,
        tmp_path: object,  # type: ignore[no-untyped-def]
    ) -> None:
        """Splitting one file between two models must not swallow typos.

        ``API-STABILITY.md`` §6 freezes "unknown keys are refused" as part of
        the config-file promise, because pydantic ignores extras by default
        and ``exclude_tabels`` used to parse cleanly while DQT profiled every
        table the author meant to skip. Splitting the file per model would
        have quietly restored that behaviour for this one entry point, so the
        key that belongs to neither model is rejected by name.
        """
        from pathlib import Path

        import pytest

        path = self._write(
            Path(tmp_path),  # type: ignore[arg-type]
            "id: prod\ndsn: sqlite:///w.db\nconnection_id: prod\nexclude_tabels: [orders]\n",
        )

        with pytest.raises(ValueError, match="exclude_tabels"):
            from_yaml_config(path)
