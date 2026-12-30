"""
dqt.mcp_server
==============

A stdlib-only, **read-only** Model Context Protocol (MCP) server over stdio,
speaking JSON-RPC 2.0. It exposes DQT's stored results -- runs, summaries,
issues, fleet health, and suggested rules -- to an MCP client (an AI agent or
a dashboard) without giving it any way to change anything.

**Read-only is structural, not a promise.** This module imports only
:mod:`json`, :mod:`sys`, the version, :class:`~dqt.common.storage.RunStore`
and :func:`dqt.suggest.suggest_rules_from_store` -- none of which can reach
:mod:`dqt.sql.cleansing`. Every tool reads the store; none writes it, and the
one write path DQT has for mutating data (cleansing) is unreachable from here
by import graph, enforced by a named test in ``test_architecture.py``. An MCP
client can therefore *look* at DQT's results but cannot *act* on the
database through this server.

**The wire format is JSON-RPC 2.0, line-delimited.** One request per input
line, one response per output line; a notification (no ``id``) draws no
response. ``initialize`` hands back the protocol revision and server info,
``tools/list`` hands back the five read-only tools, and ``tools/call`` runs
one. An unknown tool, a missing run, or a store that cannot be read comes
back as a structured JSON-RPC error object -- never a crash, never a silent
empty. The tool results are the tools' own plain JSON data; this is the
minimal JSON-RPC surface an MCP client needs, not the full content-envelope
protocol.

Example:
    from dqt.mcp_server import handle_request

    response = handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, store
    )
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, TextIO

from dqt._version import __version__
from dqt.common.storage import RunStore
from dqt.suggest import suggest_rules_from_store

#: The MCP protocol revision this server speaks.
PROTOCOL_VERSION = "2024-11-05"

#: JSON-RPC 2.0 standard error codes.
_PARSE_ERROR = -32700
_INVALID_REQUEST = -32600
_METHOD_NOT_FOUND = -32601
_INVALID_PARAMS = -32602
_INTERNAL_ERROR = -32603

_SERVER_INFO: dict[str, str] = {"name": "dqt-mcp", "version": __version__}

#: The five read-only tools, as MCP tool descriptors.
TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_runs",
        "description": "List stored pipeline runs, newest first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "connection_id": {"type": "string"},
                "status": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1},
            },
        },
    },
    {
        "name": "get_run_summary",
        "description": "One run's metadata plus its issue and score breakdown.",
        "inputSchema": {
            "type": "object",
            "properties": {"run_id": {"type": "string"}},
            "required": ["run_id"],
        },
    },
    {
        "name": "list_issues",
        "description": "A run's issues, optionally by severity or table.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "severity": {"type": "string"},
                "table_name": {"type": "string"},
            },
            "required": ["run_id"],
        },
    },
    {
        "name": "get_fleet_health",
        "description": "One aggregated-health row per connection.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "suggest_rules_from_store",
        "description": "Candidate rules derived from the most recent run.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class _ToolError(Exception):
    """A tool-level failure, reported as a structured JSON-RPC error.

    Raised by a tool handler for a condition the *caller* can act on -- an
    unknown tool name, a run that is not in the store -- as distinct from an
    internal failure, which :func:`handle_request` catches as a broad
    ``Exception`` and reports as ``-32603``.

    Example:
        raise _ToolError("Run 'run-x' is not in the store")
    """


def _tool_list_runs(store: RunStore, arguments: dict[str, Any]) -> dict[str, Any]:
    """List stored runs, newest first.

    Args:
        store: The run store to read.
        arguments: ``connection_id``, ``status`` and ``limit`` (all optional).

    Returns:
        ``{"runs": [...], "count": n}``.

    Example:
        result = _tool_list_runs(store, {"limit": 5})
    """
    runs = store.load_runs(
        connection_id=arguments.get("connection_id"),
        status=arguments.get("status"),
        limit=int(arguments.get("limit", 100)),
    )
    return {"runs": runs, "count": len(runs)}


def _tool_get_run_summary(store: RunStore, arguments: dict[str, Any]) -> dict[str, Any]:
    """Summarise one run: its metadata plus its issue and score breakdown.

    Args:
        store: The run store to read.
        arguments: ``run_id`` (required).

    Returns:
        The run row, its issue counts by severity and dimension, and its mean
        score per dimension.

    Raises:
        _ToolError: If *run_id* is not in the store.

    Example:
        summary = _tool_get_run_summary(store, {"run_id": "run-001"})
    """
    run_id = arguments.get("run_id")
    if not run_id:
        raise _ToolError("get_run_summary requires a 'run_id'")
    run = store.load_run(str(run_id))
    if run is None:
        raise _ToolError(f"Run {run_id!r} is not in the store")
    return {
        "run": run,
        "issues_by_severity": store.count_issues_by_severity(str(run_id)),
        "issues_by_dimension": store.count_issues_by_dimension(str(run_id)),
        "average_score_by_dimension": store.average_score_by_dimension(str(run_id)),
    }


def _tool_list_issues(store: RunStore, arguments: dict[str, Any]) -> dict[str, Any]:
    """List a run's issues, optionally filtered.

    Args:
        store: The run store to read.
        arguments: ``run_id`` (required), ``severity`` and ``table_name``
            (optional).

    Returns:
        ``{"issues": [...], "count": n}``.

    Raises:
        _ToolError: If ``run_id`` is missing.

    Example:
        result = _tool_list_issues(store, {"run_id": "run-001"})
    """
    run_id = arguments.get("run_id")
    if not run_id:
        raise _ToolError("list_issues requires a 'run_id'")
    issues = store.load_issues(
        str(run_id),
        severity=arguments.get("severity"),
        table_name=arguments.get("table_name"),
    )
    return {"issues": issues, "count": len(issues)}


def _tool_get_fleet_health(store: RunStore, arguments: dict[str, Any]) -> dict[str, Any]:
    """Return one aggregated-health row per connection.

    Args:
        store: The run store to read.
        arguments: Unused; the tool takes no parameters.

    Returns:
        ``{"connections": [...], "count": n}``.

    Example:
        result = _tool_get_fleet_health(store, {})
    """
    connections = store.load_fleet_summary()
    return {"connections": connections, "count": len(connections)}


def _tool_suggest_rules(store: RunStore, arguments: dict[str, Any]) -> dict[str, Any]:
    """Derive candidate rules from the most recent stored run.

    Args:
        store: The run store to read.
        arguments: Unused; the tool takes no parameters.

    Returns:
        ``{"suggestions": [...], "count": n}``.

    Raises:
        _ToolError: If the store holds no runs (the derivation has nothing to
            read, which is a caller-actionable condition, not a crash).

    Example:
        result = _tool_suggest_rules(store, {})
    """
    try:
        suggestions = suggest_rules_from_store(store)
    except ValueError as exc:
        raise _ToolError(str(exc)) from exc
    return {"suggestions": suggestions, "count": len(suggestions)}


_TOOL_HANDLERS: dict[str, Callable[[RunStore, dict[str, Any]], dict[str, Any]]] = {
    "list_runs": _tool_list_runs,
    "get_run_summary": _tool_get_run_summary,
    "list_issues": _tool_list_issues,
    "get_fleet_health": _tool_get_fleet_health,
    "suggest_rules_from_store": _tool_suggest_rules,
}


def _error(code: int, message: str, request_id: Any) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 error response.

    Args:
        code: The JSON-RPC error code.
        message: A human-readable description.
        request_id: The request's id, echoed back.

    Returns:
        The error response object.

    Example:
        err = _error(-32601, "Method not found", 1)
    """
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _success(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 success response.

    Args:
        request_id: The request's id, echoed back.
        result: The method's result payload.

    Returns:
        The success response object.

    Example:
        ok = _success(1, {"tools": []})
    """
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def handle_request(request: dict[str, Any], store: RunStore) -> dict[str, Any] | None:
    """Dispatch one JSON-RPC 2.0 request and return its response, or None.

    Pure over *request* and *store* -- no I/O -- so the whole protocol is
    testable in memory. A notification (a request with no ``id``) draws no
    response and returns ``None``; everything else returns a response object.

    Args:
        request: The parsed JSON-RPC request.
        store: The run store the tools read.

    Returns:
        A JSON-RPC response dict, or ``None`` for a notification.

    Example:
        response = handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, store
        )
    """
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        request_id = request.get("id") if isinstance(request, dict) else None
        return _error(_INVALID_REQUEST, "Invalid Request: jsonrpc must be '2.0'", request_id)

    method = request.get("method")
    request_id = request.get("id")
    if "id" not in request:
        # A notification: handled for completeness, but never answered.
        return None
    params = request.get("params") or {}
    if not isinstance(params, dict):
        return _error(_INVALID_PARAMS, "params must be an object", request_id)

    try:
        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": _SERVER_INFO,
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            result = _dispatch_tool_call(store, params)
        else:
            return _error(_METHOD_NOT_FOUND, f"Method not found: {method!r}", request_id)
    except _ToolError as exc:
        return _error(_INVALID_PARAMS, str(exc), request_id)
    except Exception as exc:  # noqa: BLE001 -- a read failure is a response, not a crash
        return _error(_INTERNAL_ERROR, f"{type(exc).__name__}: {exc}", request_id)
    return _success(request_id, result)


def _dispatch_tool_call(store: RunStore, params: dict[str, Any]) -> dict[str, Any]:
    """Run one ``tools/call`` and return its result payload.

    Args:
        store: The run store the tool reads.
        params: The call's parameters (``name`` and ``arguments``).

    Returns:
        The tool's result dict.

    Raises:
        _ToolError: If ``name`` is not one of the five tools.

    Example:
        result = _dispatch_tool_call(store, {"name": "list_runs", "arguments": {}})
    """
    name = params.get("name")
    handler = _TOOL_HANDLERS.get(name) if isinstance(name, str) else None
    if handler is None:
        raise _ToolError(f"Unknown tool: {name!r}")
    arguments = params.get("arguments") or {}
    if not isinstance(arguments, dict):
        raise _ToolError("arguments must be an object")
    return handler(store, arguments)


def serve(store_path: str, stdin: TextIO, stdout: TextIO) -> None:
    """Read JSON-RPC requests from *stdin* and write responses to *stdout*.

    The I/O loop: one line per request, one line per response, until end of
    input. A malformed line is a ``-32700`` parse error, not a crash; a
    notification draws no line. The store is opened read-only -- no schema is
    created or migrated here, so pointing this at a store DQT has not written
    surfaces as a tool error rather than a silent write.

    Args:
        store_path: The run store to read.
        stdin: The request stream (``sys.stdin`` in production).
        stdout: The response stream (``sys.stdout`` in production).

    Returns:
        None.

    Example:
        serve("dqt_runs.db", sys.stdin, sys.stdout)
    """
    store = RunStore(store_path)
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            stdout.write(json.dumps(_error(_PARSE_ERROR, "Parse error", None)) + "\n")
            continue
        response = handle_request(request, store)
        if response is not None:
            stdout.write(json.dumps(response) + "\n")


__all__ = ["PROTOCOL_VERSION", "TOOLS", "handle_request", "serve"]
