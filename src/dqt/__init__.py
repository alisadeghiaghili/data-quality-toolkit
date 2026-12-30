"""
dqt
===

Public API for DQT — SQL Data Quality Toolkit.

This module exposes the stable top-level API that DBA-facing consumers should
import directly from ``dqt`` instead of reaching into internal submodules.

Example::

    from dqt import DQTPipeline, from_dsn

    pipeline = from_dsn("sqlite:///example.db")
    result, report_path = pipeline.run()
"""

from __future__ import annotations

from pathlib import Path

from dqt._version import __version__
from dqt.classification import (
    ClassificationResult,
    SemanticType,
    classify_column,
    classify_column_name,
    classify_value,
    normalize_persian_text,
)
from dqt.common.config_loader import (
    load_connection,
    load_connection_and_pipeline,
    load_pipeline,
    load_rules,
    load_rules_from_files,
)
from dqt.common.models import (
    # Domain objects
    ColumnResult,
    # Config models
    ConnectionConfig,
    DQDimension,
    DQIssue,
    DQMetric,
    DQPipelineConfig,
    # Literal types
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
    StageError,
    TableResult,
)
from dqt.exceptions import (
    CleansingError,
    ConfigurationError,
    ConnectionConfigError,
    DQTError,
    ReadOnlyViolationError,
    RuleEvaluationError,
    StorageError,
)
from dqt.exit_codes import FAIL_ON_CHOICES, ExitCode, decide_exit_code
from dqt.semantic import SemanticFinding, validate_rules
from dqt.sql.pipeline import DQTPipeline


def from_dsn(
    dsn: str,
    *,
    connection_id: str = "default",
    config: DQPipelineConfig | None = None,
) -> DQTPipeline:
    """Create a :class:`DQTPipeline` from a raw DSN string.

    Args:
        dsn: Database connection string (e.g. ``"sqlite:///dev.db"``).
        connection_id: Logical identifier stored in :class:`ConnectionConfig`.
        config: Optional pipeline config. A default config using
            ``connection_id`` is created when omitted.

    Returns:
        A configured :class:`DQTPipeline` ready to call ``.run()`` on.

    Example::

        pipeline = from_dsn("postgresql+psycopg2://user:pass@host/db")
        result, report = pipeline.run()
    """
    connection = ConnectionConfig(id=connection_id, dsn=dsn)
    pipeline_config = config or DQPipelineConfig(connection_id=connection_id)
    return DQTPipeline(connection, pipeline_config)


def from_yaml_config(path: str | Path) -> DQTPipeline:
    """Create a :class:`DQTPipeline` from one YAML or JSON config file.

    The file supplies both the connection and the pipeline settings. It is a
    **flat** mapping of DQT config keys, not nested sections::

        id: warehouse
        dsn: sqlite:///warehouse.db
        connection_id: warehouse
        include_schemas: [main]

    A key belonging to neither :class:`ConnectionConfig` nor
    :class:`DQPipelineConfig` is refused, so a misspelling is an error rather
    than a silently ignored instruction.

    Args:
        path: Path to a YAML or JSON file holding both the connection and the
            pipeline settings.

    Raises:
        FileNotFoundError: If *path* does not exist.
        ValueError: If the file does not parse, holds a key no config model
            declares, or a model rejects the keys addressed to it.

    Returns:
        A configured :class:`DQTPipeline` ready to call ``.run()`` on.

    Example::

        pipeline = from_yaml_config("dqt.pipeline.yaml")
        result, report = pipeline.run()
    """
    connection, pipeline_config = load_connection_and_pipeline(path)
    return DQTPipeline(connection, pipeline_config)


__all__ = [
    "FAIL_ON_CHOICES",
    "ExitCode",
    "CleansingError",
    "ConfigurationError",
    "ConnectionConfigError",
    "DQTError",
    "ReadOnlyViolationError",
    "RuleEvaluationError",
    # Added 2026-12-30 for parity DQT-13: the run store's refusal, named.
    # Additive — every name above is unchanged.
    "StorageError",
    "__version__",
    "decide_exit_code",
    # Literal / enum types
    "IssueSeverity",
    "RuleStatus",
    "RunStatus",
    "SemanticType",
    # Domain objects
    "ClassificationResult",
    "ColumnResult",
    "DQIssue",
    "DQDimension",
    "DQMetric",
    "StageError",
    "DQTPipeline",
    "PipelineResult",
    "Rule",
    "RuleConfig",
    "RuleResult",
    "RuleRunResult",
    "RuleScope",
    "SamplingConfig",
    "SchemaResult",
    "TableResult",
    # Config models
    "ConnectionConfig",
    "DQPipelineConfig",
    # Classification facet
    "classify_column",
    "classify_column_name",
    "classify_value",
    "normalize_persian_text",
    # Helper constructors
    "from_dsn",
    "from_yaml_config",
    # Config loaders
    "load_connection",
    "load_pipeline",
    "load_rules",
    "load_rules_from_files",
    # Rule-file semantic validation
    # Added 2026-12-14 for parity Phase 1.5d: a rule file can be individually
    # valid and together wrong (duplicate names, duplicate checks, ranges no
    # value satisfies). Additive — the promise's other names are unchanged.
    "SemanticFinding",
    "validate_rules",
]
