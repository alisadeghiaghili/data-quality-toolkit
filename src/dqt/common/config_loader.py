"""
dqt.common.config_loader
========================

YAML/JSON configuration loading and validation for DQT.

This module provides a single entry point --- ``load_config`` --- that reads a
YAML or JSON file from disk, validates it against the appropriate Pydantic
model, and returns the strongly-typed config object.  It also provides
convenience loaders for each specific config type.

Supported config types
----------------------

* :class:`~dqt.common.models.ConnectionConfig`
* :class:`~dqt.common.models.DQPipelineConfig`
* :class:`~dqt.common.models.RuleConfig` (single rule)
* ``list[RuleConfig]`` (rule file with a top-level ``rules`` list)

File format detection
---------------------

The loader infers format from the file extension:

* ``.yaml`` / ``.yml`` → PyYAML (``pip install pyyaml``)
* ``.json`` → standard-library ``json``

Environment variable expansion
-------------------------------

Before validation, all string values are scanned for ``${VAR_NAME}``
placeholders and replaced with the corresponding environment variable.  If the
variable is not set the placeholder is left unchanged so the Pydantic
validator can catch an invalid DSN.

Example::

    from dqt.common.config_loader import load_connection, load_pipeline, load_rules

    conn   = load_connection("config/connection.yaml")
    cfg    = load_pipeline("config/pipeline.yaml")
    rules  = load_rules("examples/rules/base_rules.yaml")
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from dqt.common.models import ConnectionConfig, DQPipelineConfig, RuleConfig

try:
    import yaml as _yaml

    _YAML_AVAILABLE = True
except ImportError:
    _YAML_AVAILABLE = False

T = TypeVar("T", bound=BaseModel)

_ENV_PATTERN = re.compile(r"\$\{([^}]+)\}")


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _expand_env(value: Any) -> Any:
    """Recursively expand ``${VAR}`` placeholders in strings within a nested
    structure (dict, list, or scalar).

    Unexpanded placeholders (env var not set) are left as-is so that
    downstream Pydantic validators can report meaningful errors.

    Args:
        value: Any Python object (dict, list, str, int, etc.).

    Returns:
        Same structure with all ``${VAR}`` occurrences replaced.

    Example::

        os.environ["DB_PASS"] = "secret"
        assert _expand_env("${DB_PASS}") == "secret"
        assert _expand_env({"dsn": "${DB_PASS}"}) == {"dsn": "secret"}
    """
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    if isinstance(value, str):
        return _ENV_PATTERN.sub(lambda m: os.environ.get(m.group(1), m.group(0)), value)
    return value


def _read_file(path: Path) -> dict[str, Any]:
    """Read and parse a YAML or JSON file into a raw Python dict.

    Args:
        path: Absolute or relative path to the file.

    Returns:
        Parsed dict (top-level must be a mapping).

    Raises:
        FileNotFoundError: If *path* does not exist.
        ImportError: If the file is YAML but PyYAML is not installed.
        ValueError: If parsing fails or the top-level is not a mapping.

    Example::

        data = _read_file(Path("config/connection.yaml"))
    """
    path = Path(path).expanduser().resolve()
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    raw = path.read_text(encoding="utf-8")

    if path.suffix in (".yaml", ".yml"):
        if not _YAML_AVAILABLE:
            raise ImportError(
                "PyYAML is required to load YAML config files. Install it with: pip install pyyaml"
            )
        data = _yaml.safe_load(raw)
    else:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Failed to parse JSON config at {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(
            f"Config file must contain a top-level mapping (got {type(data).__name__}): {path}"
        )
    return data


def _validate(model: type[T], data: dict[str, Any], source: Path) -> T:
    """Validate *data* against *model*, raising a clear error on failure.

    Args:
        model: Pydantic model class to validate against.
        data: Raw dict (after env expansion).
        source: Path used only for error messages.

    Returns:
        Validated model instance.

    Raises:
        ValueError: Wrapping the Pydantic ``ValidationError`` with file context.

    Example::

        conn = _validate(ConnectionConfig, data, Path("conn.yaml"))
    """
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise ValueError(
            f"Validation failed for {model.__name__} loaded from {source}:\n{exc}"
        ) from exc


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def load_connection(path: str | Path) -> ConnectionConfig:
    """Load and validate a :class:`~dqt.common.models.ConnectionConfig` from file.

    Supports YAML (``.yaml``/``.yml``) and JSON (``.json``) files.
    ``${ENV_VAR}`` placeholders in the DSN are expanded before validation.

    Args:
        path: Path to the config file.

    Returns:
        A validated :class:`~dqt.common.models.ConnectionConfig` instance.

    Raises:
        FileNotFoundError: If the file does not exist.
        ValueError: If parsing or validation fails.

    Example::

        conn = load_connection("config/connection.yaml")
        print(conn.dsn)
    """
    p = Path(path)
    data = _expand_env(_read_file(p))
    return _validate(ConnectionConfig, data, p)


def load_pipeline(path: str | Path) -> DQPipelineConfig:
    """Load and validate a :class:`~dqt.common.models.DQPipelineConfig` from file.

    Supports YAML and JSON.  ``${ENV_VAR}`` placeholders are expanded.

    Args:
        path: Path to the config file.

    Returns:
        A validated :class:`~dqt.common.models.DQPipelineConfig` instance.

    Raises:
        FileNotFoundError: If the file does not exist.
        ValueError: If parsing or validation fails.

    Example::

        cfg = load_pipeline("config/pipeline.yaml")
        print(cfg.include_schemas)
    """
    p = Path(path)
    data = _expand_env(_read_file(p))
    return _validate(DQPipelineConfig, data, p)


def load_rules(path: str | Path) -> list[RuleConfig]:
    """Load a list of :class:`~dqt.common.models.RuleConfig` objects from file.

    The file must contain a top-level ``rules`` key whose value is a list of
    rule mapping objects.  ``${ENV_VAR}`` placeholders are expanded.

    Args:
        path: Path to a YAML or JSON rule file.

    Returns:
        List of validated :class:`~dqt.common.models.RuleConfig` instances.
        Returns an empty list if the ``rules`` key is absent or empty.

    Raises:
        FileNotFoundError: If the file does not exist.
        ValueError: If parsing or validation of any rule fails.

    Example::

        rules = load_rules("examples/rules/base_rules.yaml")
        for rule in rules:
            print(rule.name, rule.expression)
    """
    p = Path(path)
    data = _expand_env(_read_file(p))
    raw_rules = data.get("rules", [])
    if not isinstance(raw_rules, list):
        raise ValueError(
            f"Rule file must have a top-level 'rules' list (got {type(raw_rules).__name__}): {p}"
        )
    results: list[RuleConfig] = []
    for i, raw in enumerate(raw_rules):
        if not isinstance(raw, dict):
            raise ValueError(f"Rule #{i} in {p} must be a mapping, got {type(raw).__name__}.")
        results.append(_validate(RuleConfig, raw, p))
    return results


def load_rules_from_files(paths: list[str | Path]) -> list[RuleConfig]:
    """Load and merge rules from multiple files, later files overriding earlier ones.

    Rules with the same ``name`` in later files replace those from earlier files.
    The final list preserves insertion order (first-seen position) with
    overriding rules updated in place.

    Args:
        paths: Ordered list of YAML or JSON rule file paths.

    Returns:
        Merged list of :class:`~dqt.common.models.RuleConfig` instances.

    Example::

        rules = load_rules_from_files([
            "examples/rules/base_rules.yaml",
            "examples/rules/project_overrides.yaml",
        ])
    """
    merged: dict[str, RuleConfig] = {}
    for path in paths:
        for rule in load_rules(path):
            merged[rule.name] = rule
    return list(merged.values())


def load_connection_and_pipeline(
    path: str | Path,
) -> tuple[ConnectionConfig, DQPipelineConfig]:
    """Read one file into both a connection config and a pipeline config.

    A single file cannot be handed to :func:`load_connection` *and*
    :func:`load_pipeline` whole. Both models declare ``extra="forbid"``, and
    each requires a key the other refuses: :class:`ConnectionConfig` needs
    ``id`` and forbids ``connection_id``, while :class:`DQPipelineConfig`
    needs ``connection_id`` and forbids ``id``. No dict satisfies both, so
    every combined file was rejected -- which is why
    :func:`dqt.from_yaml_config` could never once succeed.

    So the file is read once and split: each model receives only the keys it
    declares. A key that *neither* model declares is still refused, because
    ``extra="forbid"`` exists so a misspelled key is an error rather than a
    silently ignored instruction, and splitting per model would otherwise
    swallow exactly the typo it was meant to catch.

    Not in :data:`__all__`: this is internal machinery for
    :func:`dqt.from_yaml_config`, not a second way for the world to read a
    config file.

    Args:
        path: Path to a YAML or JSON file holding both sets of keys.

    Returns:
        The connection config and the pipeline config, in that order.

    Raises:
        FileNotFoundError: If the file does not exist.
        ImportError: If the file is YAML and PyYAML is not installed.
        ValueError: If parsing fails, the top level is not a mapping, a key
            belongs to neither model, or either model rejects its subset.

    Example::

        connection, pipeline = load_connection_and_pipeline("dqt.yaml")
        assert pipeline.connection_id == connection.id
    """
    source = Path(path)
    data = _expand_env(_read_file(source))

    unclaimed = _unclaimed_keys(data, (ConnectionConfig, DQPipelineConfig))
    if unclaimed:
        raise ValueError(
            f"Config file {source} contains key(s) no DQT config model declares: "
            f"{sorted(unclaimed)}. Check for a misspelling -- DQT refuses unknown "
            "keys rather than ignoring them, so a typo would otherwise be read as "
            "an instruction to do nothing."
        )

    return (
        _validate(ConnectionConfig, _select(ConnectionConfig, data, source), source),
        _validate(DQPipelineConfig, _select(DQPipelineConfig, data, source), source),
    )


def _select(model: type[T], data: dict[str, Any], source: Path) -> dict[str, Any]:
    """Keep only the keys *model* declares, for a dict shared by several.

    Args:
        model: The model whose fields define the accepted keys.
        data: The raw combined mapping.
        source: Path, unused beyond keeping the signature uniform with
            :func:`_validate`.

    Returns:
        A dict containing *data*'s keys that *model* declares.

    Example::

        subset = _select(ConnectionConfig, {"id": "x", "dsn": "d"}, Path("c.yaml"))
        assert subset == {"id": "x", "dsn": "d"}
    """
    declared = set(model.model_fields)
    return {key: value for key, value in data.items() if key in declared}


def _unclaimed_keys(data: dict[str, Any], models: tuple[type[Any], ...]) -> set[str]:
    """Return the keys of *data* that none of *models* declares.

    Args:
        data: The raw combined mapping.
        models: Every model the mapping is being split between.

    Returns:
        Key names belonging to no model, or an empty set.

    Example:
        assert _unclaimed_keys({"id": "x"}, (ConnectionConfig,)) == set()
    """
    known = set().union(*(set(model.model_fields) for model in models))
    return set(data) - known


def load_fleet_members(path: str | Path) -> list[Path]:
    """Read a fleet file: the member config files a fleet run executes.

    A fleet file is a list, nothing more: ``members:`` naming existing
    per-connection config files, each later loaded through the very
    :func:`load_connection_and_pipeline` every single run uses. The fleet
    adds concurrency, not a new config dialect -- one schema to learn and
    validate, and a member that cannot drift from what a single run accepts.

    Args:
        path: The fleet YAML file.

    Returns:
        Member config paths, in file order.

    Raises:
        FileNotFoundError: If the fleet file does not exist.
        ValueError: If the top level is not a mapping, the only key is not
            ``members``, ``members`` is not a non-empty list of non-empty
            strings, or the file declares anything else.

    Example:
        members = load_fleet_members("fleet.yaml")
    """
    source = Path(path)
    data = _read_file(source)
    if not isinstance(data, dict) or set(data) != {"members"}:
        shape = sorted(data) if isinstance(data, dict) else type(data).__name__
        raise ValueError(
            f"Fleet file {source} must contain exactly one top-level key, "
            f"'members', got {shape}."
        )
    members = data["members"]
    if not isinstance(members, list) or not members:
        raise ValueError(f"Fleet file {source}: 'members' must be a non-empty list.")
    for member in members:
        if not isinstance(member, str) or not member.strip():
            raise ValueError(
                f"Fleet file {source}: 'members' entries must be non-empty "
                f"file paths, got {member!r}."
            )
    # Relative members name files beside the fleet file, not files in the
    # caller's working directory: a fleet travels with its members.
    return [
        Path(member) if Path(member).is_absolute() else source.parent / member
        for member in members
    ]


__all__ = [
    "load_connection",
    "load_fleet_members",
    "load_pipeline",
    "load_rules",
    "load_rules_from_files",
]
