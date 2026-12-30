"""The read-only MCP server over stdio (parity DQT-15).

``dqt.mcp_server`` speaks JSON-RPC 2.0 over line-delimited stdio and exposes
five read-only tools. These tests drive it entirely in memory -- ``handle_request``
is pure over a request and a store, and ``serve`` is the thin I/O loop around
it -- so the whole protocol is asserted without a subprocess except where the
point is the wire itself.

The contract's three guarantees are each held here: ``initialize`` /
``tools/list`` / ``tools/call`` for every tool work; an unknown tool or a
missing run comes back as a structured JSON-RPC error, never a crash or a
silent empty; and the server is read-only by import graph (the structural
proof lives in ``test_architecture.py::TestMcpServerIsStructurallyReadOnly``).
"""

from __future__ import annotations

import argparse
import io
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from dqt.common.models import DQIssue, DQMetric, PipelineResult
from dqt.common.storage import RunStore
from dqt.mcp_server import handle_request, serve

_TOOL_NAMES = [
    "list_runs",
    "get_run_summary",
    "list_issues",
    "get_fleet_health",
    "suggest_rules_from_store",
]


def _result(run_id: str) -> PipelineResult:
    """Build a minimal run with one completeness metric and one issue.

    Args:
        run_id: The run's identifier.

    Returns:
        A PipelineResult the tools can read.

    Example:
        result = _result("run-1")
    """
    return PipelineResult(
        run_id=run_id,
        connection_id="c1",
        started_at=datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC),
        ended_at=datetime(2026, 12, 1, 12, 5, 0, tzinfo=UTC),
        status="success",
        metrics=[
            DQMetric(
                run_id=run_id,
                dimension="completeness",
                score=0.9,
                schema_name="main",
                table_name="t",
                column_name="c",
                value=1.0,
                metadata={"null_count": 1, "row_count": 10, "distinct_count": 9},
            ),
        ],
        issues=[
            DQIssue(
                issue_id=f"{run_id}-i1",
                run_id=run_id,
                dimension="validity",
                severity="warning",
                message="one issue",
                table_name="t",
                column_name="c",
                rule_name="r",
            ),
        ],
    )


@pytest.fixture()
def store(tmp_path: Path) -> RunStore:
    """A run store holding two seeded runs."""
    s = RunStore(tmp_path / "runs.db")
    s.init_schema()
    s.save_run(_result("run-1"))
    s.save_run(_result("run-2"))
    return s


def _call(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build a ``tools/call`` request for *name*."""
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {}},
    }


class TestHandshake:
    def test_initialize_returns_protocol_and_server_info(self, store: RunStore) -> None:
        response = handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, store)
        assert response is not None
        assert response["result"]["protocolVersion"]
        assert response["result"]["serverInfo"]["name"] == "dqt-mcp"
        assert "tools" in response["result"]["capabilities"]

    def test_tools_list_names_the_five_read_only_tools(self, store: RunStore) -> None:
        response = handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, store)
        assert response is not None
        assert [tool["name"] for tool in response["result"]["tools"]] == _TOOL_NAMES

    def test_a_notification_draws_no_response(self, store: RunStore) -> None:
        assert handle_request({"jsonrpc": "2.0", "method": "initialized"}, store) is None

    def test_an_unknown_method_is_a_structured_error(self, store: RunStore) -> None:
        response = handle_request({"jsonrpc": "2.0", "id": 1, "method": "bogus"}, store)
        assert response is not None
        assert response["error"]["code"] == -32601

    def test_a_non_2_0_request_is_rejected(self, store: RunStore) -> None:
        response = handle_request({"jsonrpc": "1.0", "id": 1, "method": "tools/list"}, store)
        assert response is not None
        assert response["error"]["code"] == -32600

    def test_ping_returns_an_empty_result(self, store: RunStore) -> None:
        response = handle_request({"jsonrpc": "2.0", "id": 1, "method": "ping"}, store)
        assert response is not None
        assert response["result"] == {}

    def test_params_must_be_an_object(self, store: RunStore) -> None:
        response = handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": "nope"}, store
        )
        assert response is not None
        assert response["error"]["code"] == -32602
        assert "params must be an object" in response["error"]["message"]


class TestToolCalls:
    def test_list_runs_returns_the_stored_runs(self, store: RunStore) -> None:
        response = handle_request(_call("list_runs", {"limit": 10}), store)
        assert response is not None
        assert response["result"]["count"] == 2

    def test_get_run_summary_carries_the_breakdown(self, store: RunStore) -> None:
        response = handle_request(_call("get_run_summary", {"run_id": "run-1"}), store)
        assert response is not None
        assert response["result"]["run"]["run_id"] == "run-1"
        assert response["result"]["issues_by_severity"]["warning"] == 1

    def test_get_run_summary_of_a_missing_run_is_a_structured_error(self, store: RunStore) -> None:
        response = handle_request(_call("get_run_summary", {"run_id": "nope"}), store)
        assert response is not None
        assert response["error"]["code"] == -32602
        assert "nope" in response["error"]["message"]

    def test_list_issues_returns_the_run_s_issues(self, store: RunStore) -> None:
        response = handle_request(_call("list_issues", {"run_id": "run-1"}), store)
        assert response is not None
        assert response["result"]["count"] == 1

    def test_get_fleet_health_collapses_to_one_connection(self, store: RunStore) -> None:
        response = handle_request(_call("get_fleet_health"), store)
        assert response is not None
        assert response["result"]["count"] == 1

    def test_suggest_rules_from_store_returns_a_list(self, store: RunStore) -> None:
        response = handle_request(_call("suggest_rules_from_store"), store)
        assert response is not None
        assert isinstance(response["result"]["suggestions"], list)

    def test_an_unknown_tool_is_a_structured_error(self, store: RunStore) -> None:
        response = handle_request(_call("drop_database"), store)
        assert response is not None
        assert response["error"]["code"] == -32602
        assert "Unknown tool" in response["error"]["message"]

    def test_get_run_summary_without_a_run_id_is_a_structured_error(self, store: RunStore) -> None:
        response = handle_request(_call("get_run_summary"), store)
        assert response is not None
        assert response["error"]["code"] == -32602
        assert "run_id" in response["error"]["message"]

    def test_list_issues_without_a_run_id_is_a_structured_error(self, store: RunStore) -> None:
        response = handle_request(_call("list_issues"), store)
        assert response is not None
        assert response["error"]["code"] == -32602

    def test_arguments_must_be_an_object(self, store: RunStore) -> None:
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "list_runs", "arguments": "nope"},
        }
        response = handle_request(request, store)
        assert response is not None
        assert response["error"]["code"] == -32602
        assert "arguments must be an object" in response["error"]["message"]

    def test_suggest_on_an_empty_store_is_a_structured_error(self, tmp_path: Path) -> None:
        empty = RunStore(tmp_path / "empty.db")
        empty.init_schema()  # schema present, no runs stored
        response = handle_request(_call("suggest_rules_from_store"), empty)
        assert response is not None
        assert response["error"]["code"] == -32602
        assert "no runs" in response["error"]["message"].lower()

    def test_a_store_that_cannot_be_read_is_an_internal_error(self, tmp_path: Path) -> None:
        # A RunStore whose schema was never written: the read fails at the
        # driver, and a read failure is a response (-32603), not a crash.
        fresh = RunStore(tmp_path / "fresh.db")
        response = handle_request(_call("list_runs"), fresh)
        assert response is not None
        assert response["error"]["code"] == -32603


class TestServeLoop:
    def test_serve_answers_each_line_and_survives_a_bad_one(self, tmp_path: Path) -> None:
        # Seed a store at the path serve will open, then feed it two lines: a
        # valid request and a malformed one.
        seeded = RunStore(tmp_path / "runs.db")
        seeded.init_schema()
        seeded.save_run(_result("run-1"))

        stdin = io.StringIO(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            + "\n"
            + "this is not json\n"
        )
        stdout = io.StringIO()
        serve(str(tmp_path / "runs.db"), stdin, stdout)

        lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        assert lines[0]["result"]["tools"]
        assert lines[1]["error"]["code"] == -32700

    def test_serve_skips_blank_lines(self, tmp_path: Path) -> None:
        seeded = RunStore(tmp_path / "runs.db")
        seeded.init_schema()
        stdin = io.StringIO(
            "\n" + json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n\n"
        )
        stdout = io.StringIO()
        serve(str(tmp_path / "runs.db"), stdin, stdout)
        lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        assert len(lines) == 1
        assert lines[0]["result"] == {}


class TestCliWiring:
    def test_dqt_mcp_serves_and_exits_zero(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dqt import cli

        seeded = RunStore(tmp_path / "runs.db")
        seeded.init_schema()

        request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n"
        monkeypatch.setattr(sys, "stdin", io.StringIO(request))
        out = io.StringIO()
        monkeypatch.setattr(sys, "stdout", out)

        code = cli._cmd_mcp(argparse.Namespace(store=str(tmp_path / "runs.db")))

        assert code == 0
        assert json.loads(out.getvalue())["result"]["tools"]
