"""
dqt.cli
=======

Command-line interface for DQT.

Exposes a ``profile`` subcommand that runs the full DQT pipeline against a
SQL database and prints a rich summary to the terminal.

Usage examples::

    python -m dqt profile --dsn sqlite:///mydb.db
    python -m dqt profile --dsn postgresql://user:pass@host/db --schema public
    python -m dqt profile --dsn sqlite:///mydb.db --config dqt_config.yaml
    python -m dqt profile --dsn sqlite:///mydb.db --report-dir /tmp/reports

All log/progress output is written to stderr; only the final report path is
printed to stdout so the caller can capture it via shell substitution.

Read-only, unconditionally
--------------------------

``profile`` always opens the connection to the profiled database read-only
(:attr:`~dqt.common.models.ConnectionConfig.read_only`), and there is no flag
that changes that. ``--dry-run`` is still accepted, as an accepted no-op, so
that scripts written against an older DQT keep running; its intent is now
simply unconditional.

``--commit`` no longer exists. It used to open the connection read-write,
which only mattered while ``run()`` had a cleansing stage. Q1 removed that
stage, so the flag's sole remaining effect would have been to drop a safety
guard in exchange for nothing.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

try:
    import yaml

    _YAML_AVAILABLE = True
except ImportError:
    _YAML_AVAILABLE = False

from pydantic import ValidationError
from rich import box
from rich.console import Console
from rich.markup import escape
from rich.progress import Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.table import Table

from dqt.alerts import dispatch
from dqt.common.config_loader import (
    load_connection_and_pipeline,
    load_fleet_members,
    load_rules,
)
from dqt.common.models import (
    ActionConfig,
    ConnectionConfig,
    DQPipelineConfig,
    PipelineResult,
)
from dqt.common.storage import RunStore
from dqt.exceptions import ConfigurationError, StorageError
from dqt.exit_codes import FAIL_ON_CHOICES, ExitCode, decide_exit_code
from dqt.i18n import Language, translate
from dqt.semantic import validate_rules
from dqt.sql.monitoring import RunDiff, compare_runs
from dqt.sql.pipeline import DQTPipeline
from dqt.sql.reports import (
    export_run_json,
    generate_html_report,
    generate_pdf_report,
    render_diff_html,
)
from dqt.sql.rules import apply_rules
from dqt.sql.schema_discovery import discover_schema
from dqt.suggest import render_rules, suggest_rules, suggest_rules_from_store

_err = Console(stderr=True)
_out = Console()

#: The default RunStore filename, shared by every ``--store`` default and the
#: fallback path construction (S1192: one definition, not several).
_DEFAULT_STORE_FILENAME = "dqt_runs.db"


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


#: Shared by ``profile`` and ``check`` so the contract is described once.
#: `tests/unit/test_documented_surface.py` requires a choice-bounded flag to
#: name its choices in its own help, and two copies of that prose would drift.
_FAIL_ON_HELP = (
    "Severity at which findings make the process exit non-zero. "
    "'error' (default) fails on error and critical; 'warning' also "
    "fails on warnings; 'none' never gates on findings. A broken run "
    "still exits non-zero whatever this is set to."
)


def _build_parser() -> argparse.ArgumentParser:
    """Build and return the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="dqt",
        description="DQT — SQL Data Quality Toolkit",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # -- profile subcommand
    profile = sub.add_parser(
        "profile",
        help="Run the DQT pipeline and generate a data-quality report.",
    )
    profile.add_argument(
        "--dsn",
        required=True,
        metavar="DSN",
        help="SQLAlchemy-style DSN, e.g. sqlite:///mydb.db or postgresql://user:pass@host/db",
    )
    profile.add_argument(
        "--schema",
        dest="schema",
        default=None,
        metavar="SCHEMA",
        help="Restrict profiling to this schema (optional).",
    )
    profile.add_argument(
        "--report-dir",
        dest="report_dir",
        default=None,
        metavar="DIR",
        help="Directory for the HTML report (default: current directory).",
    )
    profile.add_argument(
        "--store",
        dest="store",
        default=None,
        metavar="PATH",
        help="Path to the RunStore SQLite file (default: dqt_runs.db).",
    )
    profile.add_argument(
        "--config",
        dest="config",
        default=None,
        metavar="FILE",
        help="Optional YAML or JSON config file with pipeline options.",
    )
    profile.add_argument(
        "--connection-id",
        dest="connection_id",
        default="cli",
        metavar="ID",
        help="Logical connection identifier stored in run history (default: cli).",
    )
    profile.add_argument(
        "--json-out",
        dest="json_out",
        default=None,
        metavar="PATH",
        help="Write a machine-readable JSON export of the run here. Exit codes are unchanged.",
    )
    profile.add_argument(
        "--only-if-changed",
        dest="only_if_changed",
        action="store_true",
        help="Skip the full run when the probe column has not moved since the "
        "previous run -- pair with --change-probe-column.",
    )
    profile.add_argument(
        "--change-probe-column",
        dest="change_probe_column",
        default=None,
        metavar="COL",
        help="Monotonic column the change gate probes (required with --only-if-changed).",
    )
    profile.add_argument(
        "--bridge-missingly",
        dest="bridge_missingly",
        action="store_true",
        help=(
            "Run the missingly bridge on every profiled table and fold its "
            "missingness analysis into the report (needs the bridges extra)."
        ),
    )
    profile.add_argument(
        "--bridge-veridist",
        dest="bridge_veridist",
        default=None,
        metavar="TABLE.COLUMN",
        help=(
            "Fit a distribution to one column with the veridist bridge and fold "
            "the fit into the report. TABLE.COLUMN or SCHEMA.TABLE.COLUMN "
            "(needs the bridges extra)."
        ),
    )
    fleet = sub.add_parser(
        "fleet",
        help="Run every member config concurrently, one store, worst exit code.",
    )
    fleet.add_argument(
        "--config",
        dest="config",
        required=True,
        metavar="FILE",
        help="Fleet file listing member config files under 'members:'.",
    )
    fleet.add_argument(
        "--store",
        dest="store",
        default=None,
        metavar="PATH",
        help="Shared RunStore SQLite file (default: dqt_runs.db).",
    )
    fleet.add_argument(
        "--report-dir",
        dest="report_dir",
        default=None,
        metavar="DIR",
        help="Directory for member HTML reports (default: current directory).",
    )
    fleet.add_argument(
        "--workers",
        dest="workers",
        type=int,
        default=4,
        metavar="N",
        help="Maximum members running at once (default: 4).",
    )
    fleet.add_argument(
        "--fail-on",
        dest="fail_on",
        choices=FAIL_ON_CHOICES,
        default="error",
        help="Findings threshold that fails a member (default: error).",
    )
    schedule = sub.add_parser(
        "schedule",
        help="Run the fleet on an interval until stopped -- the native loop.",
    )
    schedule.add_argument(
        "--config",
        dest="config",
        required=True,
        metavar="FILE",
        help="Fleet file listing member config files under 'members:'.",
    )
    schedule.add_argument(
        "--interval",
        dest="interval",
        type=int,
        default=86400,
        metavar="SECONDS",
        help="Seconds between iterations (default: 86400, a day).",
    )
    schedule.add_argument(
        "--once",
        dest="once",
        action="store_true",
        help="Run one iteration and exit -- what cron calls.",
    )
    schedule.add_argument(
        "--store",
        dest="store",
        default=None,
        metavar="PATH",
        help="Shared RunStore SQLite file (default: dqt_runs.db).",
    )
    schedule.add_argument(
        "--report-dir",
        dest="report_dir",
        default=None,
        metavar="DIR",
        help="Directory for member HTML reports (default: current directory).",
    )
    schedule.add_argument(
        "--workers",
        dest="workers",
        type=int,
        default=4,
        metavar="N",
        help="Maximum members running at once per iteration (default: 4).",
    )
    schedule.add_argument(
        "--fail-on",
        dest="fail_on",
        choices=FAIL_ON_CHOICES,
        default="error",
        help="Findings threshold that fails an iteration (default: error).",
    )
    # --commit is deliberately absent. It used to open the connection
    # read-write, which mattered while run() had a cleansing stage; Q1 removed
    # that stage, so the flag's only remaining effect would be to drop a guard
    # in exchange for nothing. --dry-run is kept as an accepted no-op because
    # scripts pass it and its intent is now simply unconditional.
    profile.add_argument(
        "--fail-on",
        choices=list(FAIL_ON_CHOICES),
        default="error",
        help=_FAIL_ON_HELP,
    )
    profile.add_argument(
        "--pdf",
        action="store_true",
        help=(
            "Also write a printable PDF beside the HTML report. Needs the "
            "'pdf' extra: pip install 'dqt[pdf]'"
        ),
    )
    profile.add_argument(
        "--language",
        choices=["en", "fa"],
        default="en",
        help=(
            "Language for the HTML and PDF reports (default: en). A 'fa' "
            "report is laid out right-to-left; database identifiers stay "
            "left-to-right inside it."
        ),
    )
    profile.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Accepted for compatibility and has no effect: profiling always "
            "opens the connection read-only and never mutates."
        ),
    )

    # -- serve subcommand
    serve = sub.add_parser(
        "serve",
        help="Serve the read-only dashboard over HTTP.",
    )
    serve.add_argument(
        "--store",
        default=_DEFAULT_STORE_FILENAME,
        help="Path to the RunStore SQLite file the dashboard reads.",
    )
    serve.add_argument(
        "--host",
        default=LOOPBACK_HOST,
        help=(
            "Address to bind. Defaults to 127.0.0.1, which is reachable only "
            "from this machine. Any other address is refused unless "
            "--allow-unauthenticated-remote-access is also given."
        ),
    )
    serve.add_argument("--port", type=int, default=8000, help="Port to bind (default 8000).")
    serve.add_argument(
        "--allow-unauthenticated-remote-access",
        action="store_true",
        help=(
            "Permit binding an address other machines can reach. The dashboard "
            "has no login, so only use this behind a reverse proxy or tunnel "
            "that authenticates."
        ),
    )

    # -- check subcommand
    check = sub.add_parser(
        "check",
        help="Evaluate rules only, without profiling. A CI gate.",
    )
    check.add_argument("--dsn", required=True, help="SQLAlchemy-style DSN.")
    check.add_argument(
        "--rules",
        action="append",
        default=None,
        help="Path to a YAML or JSON rule file. Repeatable.",
    )
    check.add_argument("--config", default=None, help="Config file supplying rule_files.")
    check.add_argument("--connection-id", default="cli", help="Logical connection identifier.")
    check.add_argument(
        "--fail-on",
        choices=list(FAIL_ON_CHOICES),
        default="error",
        help=_FAIL_ON_HELP,
    )
    check.add_argument(
        "--json-out",
        dest="json_out",
        default=None,
        metavar="PATH",
        help="Write a machine-readable JSON export of the run here. Exit codes are unchanged.",
    )

    # -- suggest-rules subcommand
    suggest = sub.add_parser(
        "suggest-rules",
        help=(
            "Propose candidate rules from a profile or a run store — a file "
            "for review, never applied."
        ),
    )
    suggest.add_argument(
        "--dsn",
        default=None,
        help="SQLAlchemy-style DSN for live profiling. Exactly one of --dsn / --from-store.",
    )
    suggest.add_argument(
        "--from-store",
        action="store_true",
        help=(
            "Derive suggestions from the most recent run in a RunStore instead of "
            "profiling live. The store holds measurements, not values, so no "
            "REFERENCE (enum) suggestions are possible in this mode."
        ),
    )
    suggest.add_argument(
        "--store",
        default=_DEFAULT_STORE_FILENAME,
        metavar="PATH",
        help="RunStore path for --from-store (default: dqt_runs.db).",
    )
    suggest.add_argument(
        "--format",
        choices=["json", "yaml"],
        default=None,
        help=("Output format (default: json, or yaml when --output ends in .yaml/.yml)."),
    )
    suggest.add_argument(
        "--schema",
        default=None,
        metavar="SCHEMA",
        help="Restrict suggestions to this schema (live profiling mode only).",
    )
    suggest.add_argument(
        "--discover-dependencies",
        action="store_true",
        help=(
            "Run dependency discovery while profiling and add UNIQUE_TOGETHER "
            "candidates for discovered composite keys (live profiling mode "
            "only; discovery scans column pairs, so it costs queries)."
        ),
    )
    suggest.add_argument(
        "--output",
        default=None,
        metavar="PATH",
        help="Write the suggested rule file here. Default: print to stdout.",
    )

    diff_runs = sub.add_parser(
        "diff-runs",
        help=(
            "Compare two stored runs: schema changes, row-count deltas, "
            "column-stat deltas, and issues appeared versus resolved."
        ),
    )
    diff_runs.add_argument(
        "--base",
        required=True,
        metavar="RUN_ID",
        help="The run to diff from (the older stored run).",
    )
    diff_runs.add_argument(
        "--target",
        required=True,
        metavar="RUN_ID",
        help="The run to diff to (the newer stored run).",
    )
    diff_runs.add_argument(
        "--store",
        default=_DEFAULT_STORE_FILENAME,
        metavar="PATH",
        help="RunStore path holding both runs (default: dqt_runs.db).",
    )
    diff_runs.add_argument(
        "--language",
        choices=["en", "fa"],
        default="en",
        help="Language of the HTML diff: en or fa (default: en).",
    )
    diff_runs.add_argument(
        "--output",
        default=None,
        metavar="PATH",
        help="Write the bilingual HTML diff here. Default: print a text summary.",
    )

    mcp = sub.add_parser(
        "mcp",
        help=(
            "Run the read-only MCP server (JSON-RPC 2.0 over stdio) over a "
            "run store: list runs, summaries, issues, fleet health, and "
            "suggested rules. Read-only by import graph -- it cannot cleanse."
        ),
    )
    mcp.add_argument(
        "--store",
        default=_DEFAULT_STORE_FILENAME,
        metavar="PATH",
        help="RunStore path to serve (default: dqt_runs.db). Opened read-only.",
    )

    return parser


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------


def _load_config_file(path: str) -> dict[str, Any]:
    """Load a YAML or JSON config file and return it as a dict.

    Args:
        path: Path to a YAML (``.yaml``/``.yml``) or JSON (``.json``) file.

    Returns:
        Parsed configuration dict.

    Raises:
        SystemExit: If the file cannot be parsed or YAML is not installed.

    Example::

        cfg = _load_config_file("dqt_config.yaml")
    """
    p = Path(path)
    if not p.exists():
        _err.print(f"[red]Config file not found:[/red] {path}")
        # 3, not 1. A missing file means DQT never reached a database, and a
        # pipeline branching on the contract must not read that as "your data
        # has errors" -- the two failures demand opposite responses.
        sys.exit(int(ExitCode.CONFIGURATION_ERROR))
    raw = p.read_text(encoding="utf-8")
    if p.suffix in (".yaml", ".yml"):
        if not _YAML_AVAILABLE:
            _err.print("[red]PyYAML is not installed.[/red] Run: pip install pyyaml")
            sys.exit(int(ExitCode.CONFIGURATION_ERROR))
        yaml_cfg: dict[str, Any] = yaml.safe_load(raw) or {}
        return yaml_cfg
    try:
        json_cfg: dict[str, Any] = json.loads(raw)
        return json_cfg
    except json.JSONDecodeError as exc:
        _err.print(f"[red]Failed to parse config JSON:[/red] {exc}")
        sys.exit(int(ExitCode.CONFIGURATION_ERROR))


def _build_connection_config(args: argparse.Namespace) -> ConnectionConfig:
    """Build a read-only :class:`ConnectionConfig` from CLI args.

    There is no flag that makes this writable, and that is the point: ``run()``
    has no cleansing stage, so a writable connection would buy nothing and
    would put a write path in a profiling run's call graph. See
    ``_build_parser`` for why ``--commit`` was removed.

    Args:
        args: Parsed CLI namespace for the ``profile`` subcommand.

    Returns:
        A validated :class:`~dqt.common.models.ConnectionConfig` with
        ``read_only`` set.

    Example::

        cfg = _build_connection_config(args)
        assert cfg.read_only is True  # always
    """
    return ConnectionConfig(
        id=args.connection_id,
        dsn=args.dsn,
        # Unconditional: see _build_parser on why --commit no longer exists.
        read_only=True,
    )


def _build_pipeline_config(
    args: argparse.Namespace,
    file_cfg: dict[str, Any],
) -> DQPipelineConfig:
    """Merge CLI args + config file into a DQPipelineConfig.

    CLI args take precedence over file values. ``rule_files`` has no CLI-level
    flag today, so a ``rule_files`` list in *file_cfg* is forwarded as-is;
    without it, the pipeline evaluates no declarative rules regardless of
    what the config file names.

    Args:
        args: Parsed CLI namespace.
        file_cfg: Dict loaded from an optional config file.

    Returns:
        A populated DQPipelineConfig.

    Example::

        cfg = _build_pipeline_config(args, {"rule_files": ["rules/base.yaml"]})
        assert cfg.rule_files == ["rules/base.yaml"]
    """
    include_schemas = None
    if args.schema:
        include_schemas = [args.schema]
    elif "include_schemas" in file_cfg:
        include_schemas = file_cfg["include_schemas"]

    # The file is handed to the model rather than copied key by key. Every
    # key added to DQPipelineConfig after this function was written had been
    # silently dropped -- sampling, profiling, classification -- and an
    # enumeration is a list somebody has to remember to extend. The model
    # already knows its own fields, and `extra="forbid"` now sees a
    # misspelled key instead of ignoring it.
    settings: dict[str, Any] = dict(file_cfg)
    settings["connection_id"] = args.connection_id
    if include_schemas is not None:
        settings["include_schemas"] = include_schemas
    settings.setdefault("rule_files", [])
    if getattr(args, "only_if_changed", False):
        settings["only_if_changed"] = True
    if getattr(args, "change_probe_column", None):
        settings["change_probe_column"] = args.change_probe_column

    return DQPipelineConfig(**settings)


_SEVERITY_STYLE = {
    "critical": "bold red",
    "error": "red",
    "warning": "yellow",
    "info": "dim",
}


def _print_metrics_table(result: PipelineResult) -> None:
    """Render run-level metrics as a Rich table on stderr.

    Args:
        result: Completed pipeline result.

    Example::

        _print_metrics_table(result)
    """
    table = Table(
        title="[bold]DQT Run Metrics[/bold]",
        box=box.ROUNDED,
        show_header=True,
        header_style="bold cyan",
    )
    table.add_column("Schema", style="dim")
    table.add_column("Table")
    table.add_column("Column")
    table.add_column("Dimension")
    table.add_column("Score", justify="right")
    table.add_column("Value", justify="right")

    run_level = [m for m in result.metrics if m.table_name is None]
    table_level = [m for m in result.metrics if m.table_name is not None and m.column_name is None]
    col_level = [m for m in result.metrics if m.column_name is not None]

    for m in run_level + table_level + col_level:
        score = m.score
        if score >= 0.9:
            score_str = f"[green]{score:.2%}[/green]"
        elif score >= 0.7:
            score_str = f"[yellow]{score:.2%}[/yellow]"
        else:
            score_str = f"[red]{score:.2%}[/red]"
        table.add_row(
            m.schema_name or "",
            m.table_name or "(run)",
            m.column_name or "",
            m.dimension,
            score_str,
            f"{m.value:.2f}" if m.value is not None else "",
        )

    _err.print(table)


def _print_issues_table(result: PipelineResult) -> None:
    """Render detected DQ issues as a Rich table on stderr.

    Args:
        result: Completed pipeline result.

    Example::

        _print_issues_table(result)
    """
    if not result.issues:
        _err.print("[green]No data-quality issues detected.[/green]")
        return

    table = Table(
        title="[bold]Data-Quality Issues[/bold]",
        box=box.ROUNDED,
        show_header=True,
        header_style="bold red",
    )
    table.add_column("Severity")
    table.add_column("Schema", style="dim")
    table.add_column("Table")
    table.add_column("Column")
    table.add_column("Dimension")
    table.add_column("Message")

    for issue in sorted(result.issues, key=lambda i: i.severity, reverse=True):
        sev_style = _SEVERITY_STYLE.get(issue.severity, "")
        table.add_row(
            f"[{sev_style}]{issue.severity.upper()}[/{sev_style}]",
            issue.schema_name or "",
            issue.table_name or "",
            issue.column_name or "",
            issue.dimension,
            issue.message,
        )

    _err.print(table)


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------


def _dispatch_alerts(
    actions: list[ActionConfig], result: PipelineResult, store_path: str | None = None
) -> None:
    """Fire the configured outbound alerts for a finished run.

    Delivery is best-effort and reported, never fatal: the exit code is a
    data-quality contract, and a webhook that has stopped answering is an
    operations problem, not a finding about the data. Outcomes go to stderr
    so stdout stays reserved for the report path.

    Cooldown suppression (parity DQT-13) engages when *store_path* names a
    store: the ``alert_state`` table there carries the windows across
    processes, and a suppressed delivery is reported as such rather than
    passed over in silence. ``dqt check`` persists no runs, so it passes no
    store and never suppresses -- a CI gate is a one-shot invocation with no
    yesterday. A store this DQT cannot use (newer than it writes) disables
    suppression with a loud note rather than failing the finished run.

    Args:
        actions: The configured actions; empty is a no-op.
        result: The finished run.
        store_path: The run store for suppression state; ``None`` disables
            suppression entirely.

    Returns:
        None.

    Example::

        _dispatch_alerts(pipeline_config.actions, result, args.store)
    """
    if not actions:
        return
    store = None
    if store_path is not None:
        store = RunStore(store_path)
        try:
            store.init_schema()  # idempotent; migrates an older store forward
        except StorageError as error:
            _err.print(f"[red]Alert suppression unavailable:[/red] {error}")
            _err.print("[red]Delivering every triggered alert without cooldowns.[/red]")
            store = None
    for outcome in dispatch(result, actions, store=store):
        if not outcome.triggered:
            continue
        scope = f" [{outcome.dimension}]" if outcome.dimension else ""
        if outcome.suppressed:
            _err.print(
                f"[yellow]Alert '{outcome.name}'{scope}: suppressed (within cooldown).[/yellow]"
            )
        elif outcome.delivered:
            _err.print(
                f"[green]Alert '{outcome.name}'{scope}: delivered "
                f"(HTTP {outcome.status_code}).[/green]"
            )
        else:
            _err.print(f"[red]Alert '{outcome.name}'{scope} FAILED: {outcome.error}[/red]")


@dataclass(frozen=True)
class FleetSuccess:
    """A member that ran: its connection, run result, and report path.

    Attributes:
        connection_id: The member's connection identifier.
        result: The completed run.
        report_path: The HTML report it wrote, or None.

    Example:
        outcome = FleetSuccess("pg", result, Path("r.html"))
    """

    connection_id: str
    result: PipelineResult
    report_path: Path | None


@dataclass(frozen=True)
class FleetFailure:
    """A member that never ran: the exception that stopped it.

    Attributes:
        connection_id: The member's connection identifier, or the config
            file's path when the config itself failed to load.
        error: What stopped it.
        phase: Where it stopped -- ``"config"`` while loading the member's
            config file (the caller can fix that), or ``"run"`` after the
            config loaded (something broke inside DQT's own machinery).
            The exit-code contract reads it: config is a 3, a run break is
            a 4, and guessing from the exception's type would blame DQT for
            a misspelled key.

    Example:
        outcome = FleetFailure("pg", ValueError("bad dsn"), phase="config")
    """

    connection_id: str
    error: Exception
    phase: Literal["config", "run"]


FleetOutcome = FleetSuccess | FleetFailure


def run_fleet(
    members: Sequence[Path],
    *,
    store_path: Path,
    report_dir: Path | None,
    workers: int = 4,
    dispatch: Callable[[list[ActionConfig], PipelineResult], None] | None = None,
) -> list[FleetOutcome]:
    """Run every member config concurrently against one store.

    The fleet is the schedule's job inside one invocation: N databases,
    one command, one store -- which is the fleet view's whole point.
    Members run in a bounded thread pool: the database drivers release the
    GIL while a query is in flight, so threads buy real parallelism for
    I/O-bound profiling, and the store's busy handler (WAL plus a thirty
    second timeout) serialises the writes that collide. A member that
    fails -- bad DSN, missing file, broken run -- becomes an outcome, not
    an exception: one dead database must not take the fleet down with it.

    Args:
        members: Member config file paths, in file order.
        store_path: The shared RunStore file every member writes to.
        report_dir: Directory for each member's HTML report, or None.
        workers: Maximum members running at once; at least 1.
        dispatch: Alert dispatcher; defaults to the command's own. Called
            per member with that member's actions and result.

    Returns:
        One outcome per member, in file order.

    Example:
        outcomes = run_fleet(members, store_path=Path("dqt_runs.db"),
                             report_dir=None, workers=4)
    """
    send = dispatch or _dispatch_alerts
    if report_dir is not None:
        report_dir.mkdir(parents=True, exist_ok=True)
    # The schema is created once, here, before the fan-out: two members
    # initialising a brand-new store at the same moment race on its
    # user_version guard -- one reads a zero version mid-creation and the
    # guard refuses. Members then only ever open an existing, correct store.
    RunStore(db_path=store_path).init_schema()

    def _run(member: Path) -> FleetOutcome:
        try:
            connection, pipeline_config = load_connection_and_pipeline(member)
        except Exception as exc:
            return FleetFailure(str(member), exc, phase="config")
        try:
            result, report_path = DQTPipeline(
                connection,
                pipeline_config,
                store_path=store_path,
                report_dir=report_dir,
            ).run()
        except Exception as exc:
            return FleetFailure(connection.id, exc, phase="run")
        send(pipeline_config.actions, result)
        return FleetSuccess(connection.id, result, report_path)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        return list(pool.map(_run, members))


def _report_outcomes(outcomes: Sequence[FleetOutcome], fail_on: str) -> int:
    """Print one line per fleet member and return the worst exit code.

    Args:
        outcomes: One outcome per member, in file order.
        fail_on: Findings threshold deciding whether findings fail a member.

    Returns:
        The worst exit code across the members, on the DQT-06 contract.

    Example:
        code = _report_outcomes(outcomes, "error")
    """
    worst = ExitCode.SUCCESS
    for outcome in outcomes:
        if isinstance(outcome, FleetFailure):
            code = (
                ExitCode.CONFIGURATION_ERROR
                if outcome.phase == "config"
                else ExitCode.INTERNAL_ERROR
            )
            print(f"{outcome.connection_id}: FAILED -- {outcome.error}")
        else:
            code = decide_exit_code(outcome.result, fail_on=fail_on)
            report = f" (report: {outcome.report_path})" if outcome.report_path else ""
            print(
                f"{outcome.connection_id}: {outcome.result.run_id} {outcome.result.status}{report}"
            )
        worst = max(worst, code)
    return int(worst)


def _cmd_fleet(args: argparse.Namespace) -> int:
    """Run every member config concurrently; exit with the worst outcome.

    Args:
        args: Parsed arguments: ``config`` (the fleet file), ``store``,
            ``report_dir``, ``workers``, ``fail_on``.

    Returns:
        The worst exit code across members, on the DQT-06 contract, so a CI
        job can gate a whole fleet with one command.

    Example:
        code = _cmd_fleet(args)
    """
    members = load_fleet_members(args.config)
    store_path = Path(args.store) if args.store else Path.cwd() / _DEFAULT_STORE_FILENAME
    report_dir = Path(args.report_dir) if args.report_dir else None
    outcomes = run_fleet(
        members, store_path=store_path, report_dir=report_dir, workers=args.workers
    )
    return _report_outcomes(outcomes, args.fail_on)


def _cmd_schedule(args: argparse.Namespace) -> int:
    """Run the fleet on an interval until stopped -- the native loop.

    A supervised service manager (systemd, NSSM, Task Scheduler) restarts
    this process when it dies; the loop itself never dies on a bad
    iteration: one member failing is reported and the next iteration runs
    anyway, because a schedule that quits on its first bad day is a
    schedule nobody trusts. Ctrl-C stops it between iterations, gracefully.

    Args:
        args: Parsed arguments: ``config`` (the fleet file), ``interval``,
            ``once``, ``store``, ``report_dir``, ``workers``, ``fail_on``.

    Returns:
        The worst exit code seen across iterations (0 on a clean stop), on
        the DQT-06 contract.

    Example:
        code = _cmd_schedule(args)
    """
    members = load_fleet_members(args.config)
    store_path = Path(args.store) if args.store else Path.cwd() / _DEFAULT_STORE_FILENAME
    report_dir = Path(args.report_dir) if args.report_dir else None
    worst = ExitCode.SUCCESS
    try:
        while True:
            outcomes = run_fleet(
                members,
                store_path=store_path,
                report_dir=report_dir,
                workers=args.workers,
            )
            worst = max(worst, ExitCode(_report_outcomes(outcomes, args.fail_on)))
            if args.once:
                return worst
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("schedule: interrupted -- stopping between iterations")
        return int(worst)


def _bridge_missingly(connection_config: ConnectionConfig, result: PipelineResult) -> bool:
    """Run the missingly bridge over every profiled table; report whether it attached.

    A missing sibling package (pandas, missingly) or a per-table failure is
    reported on stderr and skipped, never fatal: the profile already
    succeeded, and a sibling analyser is someone else's code. The import check
    stops at the first table -- if the package is absent it is absent for all
    of them, and retrying per table only repeats the same complaint.

    Args:
        connection_config: The connection the run profiled.
        result: The run result; missingness reports attach to it in place.

    Returns:
        True when at least one table's report attached.

    Example:
        attached = _bridge_missingly(config, result)
    """
    from dqt.bridges.missingly import attach_missingly_result, run_missingly, sample_table

    attached = False
    for table in sorted(result.tables.values(), key=lambda t: (t.schema_name, t.table_name)):
        try:
            frame = sample_table(connection_config, table.table_name, schema_name=table.schema_name)
            report = run_missingly(
                frame, table_name=table.table_name, schema_name=table.schema_name
            )
        except ImportError as exc:
            _err.print(f"[yellow]missingly bridge skipped:[/yellow] {escape(str(exc))}")
            break
        except Exception as exc:  # noqa: BLE001 -- a sibling's failure is not our run's
            _err.print(
                f"[yellow]missingly bridge failed on {table.table_name}:[/yellow] "
                f"{escape(str(exc))}"
            )
            continue
        attach_missingly_result(result, report)
        attached = True
    return attached


def _bridge_veridist(
    spec: str, connection_config: ConnectionConfig, result: PipelineResult
) -> bool:
    """Fit a distribution to one column with the veridist bridge.

    *spec* is ``TABLE.COLUMN`` or ``SCHEMA.TABLE.COLUMN``. An unparsable spec,
    a missing sibling package, or a fit failure is reported on stderr and
    skipped, never fatal -- like every bridge, the run has already succeeded.

    Args:
        spec: The ``TABLE.COLUMN`` (or ``SCHEMA.TABLE.COLUMN``) target.
        connection_config: The connection the run profiled.
        result: The run result; the fit attaches to it in place.

    Returns:
        True when a fit attached.

    Example:
        attached = _bridge_veridist("orders.amount", config, result)
    """
    from dqt.bridges.veridist import (
        attach_veridist_result,
        run_veridist,
        sample_numeric_column,
    )

    parts = spec.split(".")
    if len(parts) == 2:
        schema_name: str | None = None
        table_name, column_name = parts
    elif len(parts) == 3:
        schema_name, table_name, column_name = parts
    else:
        _err.print(
            f"[red]--bridge-veridist expects TABLE.COLUMN or "
            f"SCHEMA.TABLE.COLUMN, got {spec!r}.[/red]"
        )
        return False

    try:
        sample = sample_numeric_column(
            connection_config, table_name, column_name, schema_name=schema_name
        )
        analysis = run_veridist(
            sample,
            table_name=table_name,
            column_name=column_name,
            schema_name=schema_name,
        )
    except ImportError as exc:
        _err.print(f"[yellow]veridist bridge skipped:[/yellow] {escape(str(exc))}")
        return False
    except Exception as exc:  # noqa: BLE001 -- a sibling's failure is not our run's
        _err.print(f"[yellow]veridist bridge failed on {spec}:[/yellow] {escape(str(exc))}")
        return False

    attach_veridist_result(result, analysis)
    return True


def _run_sibling_bridges(
    args: argparse.Namespace,
    connection_config: ConnectionConfig,
    result: PipelineResult,
    report_path: Path,
) -> None:
    """Run the requested sibling bridges and re-render the report when they attach.

    The report is generated inside ``pipeline.run()``, before any bridge has
    run, so when a bridge attaches its findings the report is re-rendered to
    carry them. The JSON and PDF exports that follow in the command see the
    attached analyses too. Bridges are additive and never fatal: a failure is
    reported on stderr and the run's exit code is untouched.

    Args:
        args: Parsed CLI namespace (bridge_missingly, bridge_veridist, language).
        connection_config: The connection the run profiled.
        result: The run result; bridges attach to it in place.
        report_path: The report file to re-render when a bridge attaches.

    Returns:
        None.

    Example:
        _run_sibling_bridges(args, config, result, report_path)
    """
    attached = False
    if getattr(args, "bridge_missingly", False):
        attached = _bridge_missingly(connection_config, result) or attached
    if getattr(args, "bridge_veridist", None):
        attached = _bridge_veridist(args.bridge_veridist, connection_config, result) or attached
    if attached:
        generate_html_report(result, report_path, language=args.language)


def _cmd_profile(args: argparse.Namespace) -> int:
    """Execute the profile command.

    Builds ConnectionConfig + DQPipelineConfig from CLI args and an optional
    config file, runs DQTPipeline with Rich progress display, and prints
    a metrics + issues summary.

    Args:
        args: Parsed CLI namespace.

    Returns:
        Exit code (0 = success, 1 = error).

    Example::

        sys.exit(_cmd_profile(args))
    """
    file_cfg: dict[str, Any] = {}
    if args.config:
        file_cfg = _load_config_file(args.config)

    connection_config = _build_connection_config(args)
    pipeline_config = _build_pipeline_config(args, file_cfg)
    report_dir = Path(args.report_dir) if args.report_dir else Path.cwd()
    store_path = Path(args.store) if args.store else Path.cwd() / _DEFAULT_STORE_FILENAME

    pipeline = DQTPipeline(
        connection_config=connection_config,
        pipeline_config=pipeline_config,
        store_path=store_path,
        report_dir=report_dir,
        report_language=args.language,
    )

    _err.rule("[bold cyan]DQT Pipeline[/bold cyan]")

    stages = [
        "Discovering schema",
        "Profiling tables",
        "Running diagnostics",
        "Applying rules",
        "Computing metrics",
        "Monitoring",
        "Persisting results",
        "Generating HTML report",
    ]

    result: PipelineResult | None = None
    report_path: Path | None = None

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        TimeElapsedColumn(),
        console=_err,
        transient=True,
    ) as progress:
        task = progress.add_task("Initializing...", total=len(stages))
        for stage in stages:
            progress.update(task, description=stage)
            if stage == "Generating HTML report":
                # Run the full pipeline on the last meaningful stage label
                try:
                    result, report_path = pipeline.run()
                except Exception as exc:  # noqa: BLE001
                    # NEW-B means run() reports rather than raises, so reaching
                    # here is DQT breaking, not the data being bad.
                    _err.print(f"[red]Internal error:[/red] {exc}")
                    return int(ExitCode.INTERNAL_ERROR)
            progress.advance(task)

    if result is None or report_path is None:
        _err.print("[red]Pipeline did not complete.[/red]")
        return int(ExitCode.INTERNAL_ERROR)

    # Opt-in sibling analyses fold into this result before the exports below
    # (PDF, JSON) and re-render the report, which was generated inside run().
    _run_sibling_bridges(args, connection_config, result, report_path)

    status_style = "green" if result.status == "success" else "red"
    status_text = f"[{status_style}]{result.status}[/{status_style}]"
    _err.rule("[bold]Results[/bold]")
    _err.print(
        f"[bold]Run ID:[/bold] {result.run_id}  "
        f"[bold]Status:[/bold] {status_text}  "
        f"[bold]Tables:[/bold] {len(result.tables)}  "
        f"[bold]Metrics:[/bold] {len(result.metrics)}  "
        f"[bold]Issues:[/bold] {len(result.issues)}"
    )

    _print_metrics_table(result)
    _print_issues_table(result)

    _err.rule()
    _err.print(f"[bold]Report:[/bold] {report_path}")

    for stage_error in result.stage_errors:
        _err.print(f"[yellow]{stage_error.stage}:[/yellow] {stage_error.message}")

    if getattr(args, "pdf", False):
        pdf_path = generate_pdf_report(result, args.report_dir, language=args.language)
        _err.print(f"[bold]PDF:[/bold] {pdf_path}")

    if args.json_out:
        Path(args.json_out).write_text(export_run_json(result) + "\n", encoding="utf-8")
        _err.print(f"[bold]JSON:[/bold] {args.json_out}")

    _dispatch_alerts(pipeline_config.actions, result, args.store)

    # Only the report path goes to stdout for shell capture
    _out.print(str(report_path))
    return int(decide_exit_code(result, fail_on=args.fail_on))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


#: The address the dashboard binds unless told otherwise. Reachable only from
#: the machine running it.
LOOPBACK_HOST = "127.0.0.1"

#: Addresses that reach no further than this machine. ``localhost`` is
#: included by name because that is what people type; the two IPs are its
#: IPv4 and IPv6 forms.
_LOOPBACK_ADDRESSES = frozenset({LOOPBACK_HOST, "localhost", "::1"})


def resolve_bind_host(host: str, *, allow_remote: bool) -> str:
    """Return *host* if it is safe to bind, or refuse.

    The dashboard has **no authentication**, and what it serves is not the
    stored numbers so much as the shape of the database behind them: schema
    names, table names, column names, and a ranked list of where the data is
    weakest. That is reconnaissance, and binding it to a reachable address
    publishes it to everyone who can open the port.

    ``dqt.ui.app`` has always said so in its docstring, and `VIZ-0` tests
    that it does. But a docstring is read by people editing DQT, not by the
    person starting a server -- and until this command existed, DQT never
    called ``uvicorn.run``, so there was no moment at which to refuse. This
    is that moment.

    Args:
        host: The address the operator asked to bind.
        allow_remote: Whether the operator explicitly accepted the risk.

    Returns:
        *host*, unchanged, when binding it is permitted.

    Raises:
        ConfigurationError: When *host* is reachable from other machines and
            *allow_remote* is False.

    Example:
        assert resolve_bind_host("127.0.0.1", allow_remote=False) == "127.0.0.1"
    """
    if allow_remote or host in _LOOPBACK_ADDRESSES:
        return host

    raise ConfigurationError(
        f"Refusing to bind {host!r}: the dashboard has no authentication, and "
        "that address is reachable from other machines. What it would publish "
        "is your schema -- table names, column names, and a list of exactly "
        "where the data is weakest -- to anyone who can open the port. "
        "Bind 127.0.0.1 and reach it through an SSH tunnel, or put a reverse "
        "proxy that authenticates in front of it. If something already "
        "authenticates in front of DQT, pass "
        "--allow-unauthenticated-remote-access to say so."
    )


def _run_server(host: str, port: int, store: str) -> None:
    """Start the dashboard. Separated so the refusal can be tested without binding a port.

    Args:
        host: Already-validated bind address.
        port: Port to bind.
        store: Path to the RunStore the dashboard reads.

    Returns:
        None. Blocks until the server stops.

    Example:
        _run_server("127.0.0.1", 8000, "dqt_runs.db")
    """
    import os

    os.environ["DQT_STORE_PATH"] = store
    try:
        import uvicorn
    except ImportError as error:  # pragma: no cover - exercised by the message test
        raise ConfigurationError(
            "The dashboard needs the 'ui' extra, which is not installed. "
            "Install it with: pip install 'dqt[ui]'"
        ) from error

    from dqt.ui.app import app

    uvicorn.run(app, host=host, port=port)


def _cmd_serve(args: argparse.Namespace) -> int:
    """Validate the bind address, then serve.

    Validation happens **before** anything binds. A guard that fired after
    the port was open would already have failed.

    Args:
        args: Parsed ``serve`` arguments.

    Returns:
        The process exit code.

    Example:
        code = _cmd_serve(args)
    """
    host = resolve_bind_host(args.host, allow_remote=args.allow_unauthenticated_remote_access)
    if host not in _LOOPBACK_ADDRESSES:
        _err.print(
            f"[yellow]Warning:[/yellow] serving on {host} with no authentication. "
            "Anyone who can reach this port can read your schema."
        )
    _err.print(f"[bold]Dashboard:[/bold] http://{host}:{args.port}/ui  (store: {args.store})")
    _run_server(host, args.port, args.store)
    return int(ExitCode.SUCCESS)


def _cmd_check(args: argparse.Namespace) -> int:
    """Evaluate rules against the database, without profiling.

    Rules need discovered tables, not profiles, so this is genuinely cheaper
    than a profile run -- which is the only reason it is worth having as a
    separate CI step.

    Args:
        args: Parsed ``check`` arguments.

    Returns:
        The process exit code, from the same contract ``profile`` uses.

    Raises:
        ConfigurationError: When no rules were supplied. A gate that checks
            nothing must not report success.

    Example:
        code = _cmd_check(args)
    """
    file_cfg: dict[str, Any] = _load_config_file(args.config) if args.config else {}
    rule_paths = list(args.rules or [])
    rule_paths.extend(file_cfg.get("rule_files", []))

    # check does not build a DQPipelineConfig, so the actions are validated
    # here rather than by the model — and validated *before* the rules run,
    # because a config problem must exit 3 without checking anything.
    try:
        actions = [ActionConfig.model_validate(item) for item in file_cfg.get("actions", [])]
    except ValidationError as exc:
        raise ConfigurationError(f"Invalid 'actions' entry in the config file: {exc}") from exc

    # Naming the same file in both --rules and a config's rule_files loaded
    # it twice, so every violation was counted twice. Nothing errored and the
    # numbers looked plausible, which is the worst way for a count to be
    # wrong. Resolved before comparing, so "rules.yaml" and "./rules.yaml"
    # are recognised as one file.
    seen: set[Path] = set()
    rules: list[Any] = []
    for path in rule_paths:
        resolved = Path(path).resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        try:
            rules.extend(load_rules(path))
        except ValueError as exc:
            # load_rules wraps a rule's pydantic ValidationError (an invalid
            # dimension, name, params, ...) in a ValueError. NEW-V's contract:
            # a configuration problem exits 3, never 1 -- exit 1 with a
            # traceback tells a CI job the data has problems when the run
            # never happened. Rule files are configuration.
            raise ConfigurationError(f"rule file {path} is invalid: {exc}") from exc

    if not rules:
        raise ConfigurationError(
            "No rules to check. `dqt check` gates a build on rules, so running "
            "it with none would report a clean bill of health for a check that "
            "never happened. Pass --rules PATH, or a --config naming rule_files."
        )

    # Semantic validation (parity 1.5d): the rule file can be individually
    # valid and together wrong — shared names, duplicate checks, ranges no
    # value satisfies. Advisory: named on stderr before any database work,
    # the run proceeds, and the exit code stays the data's verdict.
    for finding in validate_rules(rules):
        _err.print(f"[yellow]semantic[/yellow] {finding.kind}: {escape(finding.message)}")

    connection_config = ConnectionConfig(id=args.connection_id, dsn=args.dsn)
    tables = discover_schema(connection_config)
    run_id = f"check-{uuid.uuid4().hex[:12]}"
    issues, rule_runs = apply_rules(run_id, connection_config, rules, tables)

    moment = datetime.now(UTC)
    result = PipelineResult(
        run_id=run_id,
        connection_id=connection_config.id,
        started_at=moment,
        ended_at=moment,
        status="success",
        issues=issues,
        rules_run=rule_runs,
    )

    _err.rule("[bold]Rule check[/bold]")
    for rule_run in rule_runs:
        _err.print(
            f"  {rule_run.rule_name}: {rule_run.targets_checked} target(s), "
            f"{rule_run.targets_failed} failed, {rule_run.targets_error} error(s)"
        )
    _print_issues_table(result)

    _dispatch_alerts(actions, result)

    if args.json_out:
        Path(args.json_out).write_text(export_run_json(result) + "\n", encoding="utf-8")
        _err.print(f"[bold]JSON:[/bold] {args.json_out}")

    return int(decide_exit_code(result, fail_on=args.fail_on))


def _validate_suggest_source(args: argparse.Namespace) -> None:
    """Refuse an ambiguous or empty source choice before any work runs.

    Split out of :func:`_cmd_suggest_rules` so the command body stays the
    command and the source contract — exactly one source, and --schema is
    live-only — lives in one place (S3776).

    Args:
        args: Parsed CLI arguments (dsn, from_store, schema).

    Raises:
        ConfigurationError: If both sources, neither source, or a live-only
            flag with --from-store are given.

    Example:
        _validate_suggest_source(args)
    """
    if args.from_store and args.dsn:
        raise ConfigurationError(
            "Use either --dsn (live profile) or --from-store (run store), not both."
        )
    if not args.from_store and not args.dsn:
        raise ConfigurationError(
            "Provide --dsn for a live profile, or --from-store to suggest from a run store."
        )
    if args.schema and args.from_store:
        raise ConfigurationError(
            "--schema filters live discovery; it does not apply to --from-store."
        )


def _collect_suggestions(args: argparse.Namespace) -> list[dict[str, Any]]:
    """Gather the candidate rules from the chosen source.

    Split out of :func:`_cmd_suggest_rules` so the command body stays the
    command and the two sources — live profile or run store — each read as
    one branch (S3776).

    Args:
        args: Parsed CLI arguments (from_store, store, dsn, schema,
            discover_dependencies).

    Returns:
        The suggestion dicts, in emission order.

    Raises:
        ConfigurationError: If --from-store names a missing store, or the
            store holds no runs (a configuration state, NEW-V: exit 3).

    Example:
        suggestions = _collect_suggestions(args)
    """
    if args.from_store:
        store_path = Path(args.store)
        if not store_path.exists():
            raise ConfigurationError(f"No RunStore at {store_path}; run `dqt profile` first.")
        try:
            return suggest_rules_from_store(RunStore(store_path))
        except ValueError as error:
            # "no runs" is a configuration state of the chosen source, not
            # a data verdict — NEW-V: it exits 3, never 1.
            raise ConfigurationError(str(error)) from error
    connection_config = ConnectionConfig(id="suggest-rules", dsn=args.dsn)
    tables = discover_schema(connection_config)
    if args.schema:
        tables = [table for table in tables if table.schema_name == args.schema]
    return suggest_rules(
        connection_config, tables, discover_dependencies=args.discover_dependencies
    )


def _cmd_suggest_rules(args: argparse.Namespace) -> int:
    """Derive candidate rules from a live profile or a run store.

    The suggestions are proposals, not verdicts: they carry ``severity:
    warning`` and the file is only useful once a DBA has read it. Nothing
    here is applied to the database or to a pipeline.

    Two sources, exactly one: ``--dsn`` profiles live (the original mode,
    including REFERENCE enum suggestions), ``--from-store`` derives from
    the most recent run's stored column statistics (no enum suggestions —
    the store holds measurements, not values). The review file is JSON or
    YAML: ``--format`` wins, otherwise a ``.yaml``/``.yml`` output path
    selects YAML and anything else JSON.

    Args:
        args: Parsed CLI arguments (dsn, from_store, store, format,
            schema, output).

    Returns:
        Exit code 0 on success. Configuration errors exit 3 via main().

    Example:
        code = _cmd_suggest_rules(
            argparse.Namespace(
                dsn="sqlite:///d.db",
                from_store=False,
                store="dqt_runs.db",
                format=None,
                schema=None,
                output=None,
            )
        )
    """
    _validate_suggest_source(args)
    suggestions = _collect_suggestions(args)

    fmt = args.format
    if fmt is None:
        fmt = (
            "yaml"
            if args.output and str(args.output).lower().endswith((".yaml", ".yml"))
            else "json"
        )
    payload = render_rules(suggestions, fmt)

    if args.output:
        Path(args.output).write_text(payload, encoding="utf-8")
        _err.print(f"[bold]Suggested {len(suggestions)} rules ({fmt})[/bold] -> {args.output}")
    else:
        print(payload, end="")
    return int(ExitCode.SUCCESS)


def _diff_text_summary(diff: RunDiff, language: Language) -> str:
    """Render a run diff as a plain-text summary for the terminal.

    The HTML file is the artifact; this is the glance. Same facts, no
    markup: every count and delta the diff carries, one line each, in the
    language asked for.

    Args:
        diff: The run diff to summarize.
        language: The summary's language.

    Returns:
        Newline-joined summary lines, no trailing newline.

    Example:
        text = _diff_text_summary(diff, "en")
    """
    lines = [f"{translate('compare_runs', language)}: {diff.base_run_id} -> {diff.target_run_id}"]
    for label, keys in (
        (translate("tables_added", language), diff.tables_added),
        (translate("tables_removed", language), diff.tables_removed),
        (translate("columns_added", language), diff.columns_added),
        (translate("columns_removed", language), diff.columns_removed),
    ):
        suffix = f" ({', '.join(keys)})" if keys else ""
        lines.append(f"{label}: {len(keys)}{suffix}")
    for key, value in diff.row_count_deltas.items():
        lines.append(f"{translate('row_count_changes', language)}: {key} {value:+d}")
    lines.append(f"{translate('column_changes', language)}: {len(diff.column_deltas)}")
    lines.append(f"{translate('new_issues', language)}: {len(diff.new_issues)}")
    lines.append(f"{translate('resolved_issues', language)}: {len(diff.resolved_issues)}")
    return "\n".join(lines)


def _cmd_diff_runs(args: argparse.Namespace) -> int:
    """Compare two stored runs and print or write the diff.

    An inspection command, not a gate: it reads the run store only and exits
    0 whenever the comparison itself worked, whatever it found. A run that
    is not in the store is a wrong argument, not a data finding, and exits
    with the configuration code rather than a findings code.

    Args:
        args: Parsed CLI arguments (base, target, store, language, output).

    Returns:
        Exit code 0 on success, 3 when a run is not stored.

    Example:
        code = _cmd_diff_runs(
            argparse.Namespace(
                base="run-001",
                target="run-002",
                store="dqt_runs.db",
                language="en",
                output=None,
            )
        )
    """
    store = RunStore(args.store)
    try:
        diff = compare_runs(store, args.base, args.target)
    except ValueError as error:
        _err.print(f"[red]{error}[/red]")
        return int(ExitCode.CONFIGURATION_ERROR)

    if args.output:
        html = render_diff_html(diff, args.language)
        Path(args.output).write_text(html, encoding="utf-8")
        _err.print(f"[bold]Diff {args.base} -> {args.target}[/bold] -> {args.output}")
    else:
        print(_diff_text_summary(diff, args.language), end="")
    return int(ExitCode.SUCCESS)


def _cmd_mcp(args: argparse.Namespace) -> int:
    """Run the read-only MCP server over stdio.

    The server reads JSON-RPC 2.0 requests from stdin and writes responses to
    stdout until end of input; it exposes DQT's stored results to an MCP
    client and, by import graph, cannot reach cleansing -- an agent looking at
    DQT's results through this server cannot change the database. The store is
    opened read-only: no schema is created or migrated here.

    Args:
        args: Parsed CLI arguments (store).

    Returns:
        Exit code 0 once stdin closes.

    Example:
        code = _cmd_mcp(argparse.Namespace(store="dqt_runs.db"))
    """
    from dqt.mcp_server import serve

    serve(str(args.store), sys.stdin, sys.stdout)
    return int(ExitCode.SUCCESS)


def main() -> None:
    """CLI entry point — parse args and dispatch to the appropriate command.

    Example::

        # In pyproject.toml:
        # [project.scripts]
        # dqt = "dqt.cli:main"
    """
    parser = _build_parser()
    args = parser.parse_args()

    handlers = {
        "profile": _cmd_profile,
        "fleet": _cmd_fleet,
        "schedule": _cmd_schedule,
        "serve": _cmd_serve,
        "check": _cmd_check,
        "suggest-rules": _cmd_suggest_rules,
        "diff-runs": _cmd_diff_runs,
        "mcp": _cmd_mcp,
    }
    handler = handlers.get(args.command)
    if handler is None:
        parser.print_help()
        sys.exit(1)

    try:
        sys.exit(handler(args))
    except ConfigurationError as error:
        # Exit 3, never 1. `NEW-V` was config errors exiting 1, which tells a
        # CI job the data has problems when the run never happened.
        _err.print(f"[red]Configuration error:[/red] {error}")
        sys.exit(int(ExitCode.CONFIGURATION_ERROR))


if __name__ == "__main__":
    main()
