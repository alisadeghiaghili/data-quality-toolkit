"""Outbound alerts — the trigger ladder, the payload, the masking, the delivery.

Phase 1.1 of the competitive parity roadmap (`PARITY_ROADMAP_FA.md` in the
engineering records): DQT had no way to tell a human that a run went wrong.
The exit code is for CI; a scheduled job needs a page. The design borrows
from three places — Great Expectations' checkpoint action catalog (trigger
conditions `all`/`on_failure`/`on_critical_failure`/`warning`), elementary's
alert routing (named actions, outcomes), dqx's condition-gated actions
(design study only: its license forbids code reuse) — and is implemented
stdlib-only (`urllib.request`, `json`), because "no new third-party
dependencies just in case" is a repo rule and webhooks do not need a
library.

What v1 deliberately does **not** do, recorded so it is not mistaken for an
oversight: no cross-process suppression or grouping (a scheduled job is a
fresh process each run, and honest suppression needs durable state — the
RunStore's refuse-don't-migrate schema is the wrong home for it), no email,
no Slack/Teams-native card formats (both accept a plain `{"text": ...}`
webhook payload, which is what is sent), no retries.

The security rule this file holds hardest: **a webhook URL is a credential**
(Slack hooks embed a token in the path). No error message, log line, or
exception text may contain the configured URL, its path, or its userinfo —
`_mask_url` and the exception sanitiser in `dqt.alerts` exist for exactly
that, and the tests below check it from both directions.
"""

from __future__ import annotations

import json
import threading
import urllib.error
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from dqt.alerts import MAX_ISSUES_IN_PAYLOAD, dispatch
from dqt.alerts import _mask_url as mask_url
from dqt.common.models import (
    ActionConfig,
    DQIssue,
    DQPipelineConfig,
    PipelineResult,
)


def _issue(severity: str, index: int = 0) -> DQIssue:
    """Build one issue of the given severity.

    Args:
        severity: One of the four closed severity values.
        index: Distinguishes otherwise-identical issues.

    Returns:
        A DQIssue scoped to a fake table and column.

    Example:
        issue = _issue("error")
    """
    return DQIssue(
        issue_id=f"iss-{index}",
        run_id="run-test",
        dimension="validity",
        severity=severity,  # type: ignore[arg-type]
        message=f"issue {index} of severity {severity}",
        schema_name="main",
        table_name="orders",
        column_name="amount",
    )


def _result(status: str, severities: tuple[str, ...] = ()) -> PipelineResult:
    """Build a PipelineResult with the given status and issue severities.

    Args:
        status: ``"success"``, ``"partial"`` or ``"failed"``.
        severities: Severities of the issues to attach.

    Returns:
        A minimal result carrying exactly what the triggers read.

    Example:
        result = _result("failed", ("critical",))
    """
    return PipelineResult(
        run_id="run-test",
        connection_id="conn-test",
        started_at=datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC),
        ended_at=datetime(2026, 12, 13, 12, 5, 0, tzinfo=UTC),
        status=status,  # type: ignore[arg-type]
        issues=[_issue(sev, i) for i, sev in enumerate(severities)],
    )


def _action(
    url: str = "https://example.invalid/hook", *, name: str = "test-alert", **kwargs: Any
) -> ActionConfig:
    """Build an ActionConfig with test-friendly defaults.

    Args:
        url: The webhook URL.
        name: The action label.
        **kwargs: Field overrides.

    Returns:
        An ActionConfig.

    Example:
        action = _action("https://hooks.slack.test/services/X")
    """
    return ActionConfig(name=name, url=url, **kwargs)


class _RecordingTransport:
    """A transport that records what it was given and returns a fixed status.

    Attributes:
        calls: One ``(url, body, timeout)`` tuple per delivery attempt.
    """

    def __init__(self, status: int = 200, raises: Exception | None = None) -> None:
        self.calls: list[tuple[str, bytes, float]] = []
        self.status = status
        self.raises = raises

    def __call__(self, url: str, body: bytes, timeout: float) -> int:
        self.calls.append((url, body, timeout))
        if self.raises is not None:
            raise self.raises
        return self.status


class TestTriggerLadder:
    """The four conditions form a widening ladder over the same two facts."""

    @pytest.mark.parametrize(
        ("condition", "status", "severities", "expected"),
        [
            ("all", "success", (), True),
            ("all", "failed", (), True),
            ("on_failure", "success", (), False),
            ("on_failure", "success", ("critical",), False),
            ("on_failure", "partial", (), True),
            ("on_failure", "failed", (), True),
            ("on_critical_failure", "success", (), False),
            ("on_critical_failure", "success", ("warning",), False),
            ("on_critical_failure", "success", ("error",), True),
            ("on_critical_failure", "success", ("critical",), True),
            ("on_critical_failure", "partial", (), True),
            ("warning", "success", (), False),
            ("warning", "success", ("info",), False),
            ("warning", "success", ("warning",), True),
            ("warning", "success", ("error",), True),
            ("warning", "failed", (), True),
        ],
    )
    def test_the_ladder(
        self, condition: str, status: str, severities: tuple[str, ...], expected: bool
    ) -> None:
        """Every rung, both directions, from the result's two facts."""
        transport = _RecordingTransport()
        outcomes = dispatch(
            _result(status, severities), [_action(on=condition)], transport=transport
        )
        assert len(outcomes) == 1
        assert outcomes[0].triggered is expected
        if not expected:
            assert transport.calls == [], "a non-triggered action must not send anything"

    def test_a_non_triggered_action_is_reported_as_such(self) -> None:
        """The outcome says 'not triggered', not 'delivered' — silence about
        a condition that never fired would be indistinguishable from failure."""
        outcomes = dispatch(
            _result("success"), [_action(on="on_failure")], transport=_RecordingTransport()
        )
        assert outcomes[0].triggered is False
        assert outcomes[0].delivered is None
        assert outcomes[0].error is None


class TestPayload:
    """What the webhook receives."""

    def test_the_issue_list_is_bounded(self) -> None:
        """AGENTS.md: a payload must never materialise the whole violating set."""
        result = _result("failed", ("error",) * (MAX_ISSUES_IN_PAYLOAD + 5))
        transport = _RecordingTransport()
        dispatch(result, [_action(on="all")], transport=transport)

        payload = json.loads(transport.calls[0][1])
        assert len(payload["issues"]) == MAX_ISSUES_IN_PAYLOAD
        assert payload["counts"]["issues"] == MAX_ISSUES_IN_PAYLOAD + 5
        assert payload["counts"]["by_severity"]["error"] == MAX_ISSUES_IN_PAYLOAD + 5

    def test_the_payload_carries_identity_and_trigger(self) -> None:
        """A page that does not say which run, on which connection, under
        which condition, sends the DBA hunting."""
        transport = _RecordingTransport()
        dispatch(_result("partial"), [_action(on="on_failure")], transport=transport)

        payload = json.loads(transport.calls[0][1])
        assert payload["run_id"] == "run-test"
        assert payload["connection_id"] == "conn-test"
        assert payload["status"] == "partial"
        assert payload["trigger"] == "on_failure"
        assert payload["source"] == "dqt"

    def test_the_text_field_is_a_readable_line(self) -> None:
        """Slack and Teams render `text`; a generic consumer gets the rest."""
        transport = _RecordingTransport()
        dispatch(_result("failed", ("critical",)), [_action(on="all")], transport=transport)

        payload = json.loads(transport.calls[0][1])
        assert "run-test" in payload["text"]
        assert "failed" in payload["text"]
        assert "1 critical" in payload["text"]

    def test_stage_errors_are_included(self) -> None:
        """A partial run's payload must say which stage broke."""
        result = _result("partial")
        result.stage_errors.append(_stage_error())
        transport = _RecordingTransport()
        dispatch(result, [_action(on="all")], transport=transport)

        payload = json.loads(transport.calls[0][1])
        assert payload["stage_errors"] == [
            {"stage": "profiling", "message": "boom", "exception_type": "RuntimeError"}
        ]


def _stage_error() -> Any:
    from dqt.common.models import StageError

    return StageError(stage="profiling", message="boom", exception_type="RuntimeError")


class TestMasking:
    """A webhook URL is a credential; it never reaches a log or an error."""

    def test_the_path_and_userinfo_are_masked(self) -> None:
        masked = mask_url("https://user:token@hooks.slack.com/services/T1/B2/XYZ")
        assert "token" not in masked
        assert "XYZ" not in masked
        assert "services" not in masked
        assert "hooks.slack.com" in masked

    def test_a_plain_url_keeps_its_host_and_loses_its_path(self) -> None:
        masked = mask_url("https://example.com/hook/secret-path?q=1")
        assert "example.com" in masked
        assert "secret-path" not in masked
        assert "q=1" not in masked

    def test_an_exception_text_carrying_the_url_is_sanitised(self) -> None:
        """The belt-and-braces path: even a transport that embeds the full
        URL in its exception must not leak it through the outcome."""
        url = "https://hooks.test/services/T1/B2/TOKEN123"
        transport = _RecordingTransport(raises=ValueError(f"bad url {url}"))
        outcomes = dispatch(_result("failed"), [_action(url=url, on="all")], transport=transport)

        assert outcomes[0].delivered is False
        assert outcomes[0].error is not None
        assert "TOKEN123" not in outcomes[0].error
        assert url not in outcomes[0].error
        assert "hooks.test" in outcomes[0].error  # the host survives; it is diagnostic


class TestDelivery:
    """Transport outcomes become AlertOutcomes; dispatch never raises."""

    def test_a_200_is_delivered(self) -> None:
        transport = _RecordingTransport(status=200)
        outcomes = dispatch(_result("failed"), [_action(on="all")], transport=transport)
        assert outcomes[0].delivered is True
        assert outcomes[0].status_code == 200
        assert outcomes[0].error is None

    def test_a_503_returned_by_the_transport_is_not_delivered(self) -> None:
        transport = _RecordingTransport(status=503)
        outcomes = dispatch(_result("failed"), [_action(on="all")], transport=transport)
        assert outcomes[0].delivered is False
        assert outcomes[0].status_code == 503
        assert "503" in (outcomes[0].error or "")

    def test_an_http_error_becomes_an_outcome_not_an_exception(self) -> None:
        error = urllib.error.HTTPError(
            "https://example.invalid/hook", 500, "Internal Server Error", {}, None
        )  # type: ignore[arg-type]
        transport = _RecordingTransport(raises=error)
        outcomes = dispatch(_result("failed"), [_action(on="all")], transport=transport)
        assert outcomes[0].delivered is False
        assert outcomes[0].status_code == 500

    def test_a_connection_failure_becomes_an_outcome(self) -> None:
        transport = _RecordingTransport(raises=urllib.error.URLError("Connection refused"))
        outcomes = dispatch(_result("failed"), [_action(on="all")], transport=transport)
        assert outcomes[0].delivered is False
        assert "Connection refused" in (outcomes[0].error or "")

    def test_dispatch_survives_anything(self) -> None:
        """One broken action must not take the others — or the run — with it."""
        transport = _RecordingTransport(raises=RuntimeError("exploded"))
        outcomes = dispatch(
            _result("failed"),
            [_action(name="a", on="all"), _action(name="b", on="all")],
            transport=transport,
        )
        assert len(outcomes) == 2
        assert all(o.delivered is False for o in outcomes)

    def test_the_configured_timeout_reaches_the_transport(self) -> None:
        transport = _RecordingTransport()
        dispatch(_result("failed"), [_action(on="all", timeout_seconds=3.5)], transport=transport)
        assert transport.calls[0][2] == 3.5


class TestActionConfigValidation:
    """The config is frozen surface; it validates like the rest of it."""

    def test_defaults(self) -> None:
        action = ActionConfig(name="x", url="https://example.com/hook")
        assert action.type == "webhook"
        assert action.on == "on_failure"
        assert action.timeout_seconds == 10.0

    def test_unknown_keys_are_refused(self) -> None:
        with pytest.raises(ValidationError):
            ActionConfig(name="x", url="https://example.com/hook", retry=3)

    def test_unknown_trigger_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            ActionConfig(name="x", url="https://example.com/hook", on="sometimes")

    @pytest.mark.parametrize("url", ["ftp://example.com/hook", "https://", "not-a-url", ""])
    def test_non_http_urls_are_refused(self, url: str) -> None:
        with pytest.raises(ValidationError):
            ActionConfig(name="x", url=url)

    def test_the_pipeline_config_carries_actions_and_defaults_to_empty(self) -> None:
        config = DQPipelineConfig(connection_id="c")
        assert config.actions == []
        populated = DQPipelineConfig(connection_id="c", actions=[_action()])
        assert len(populated.actions) == 1


class TestLocalServerEndToEnd:
    """The real transport against a real localhost server — no mocks, no
    network. This is the test that proves `urlopen` wiring, JSON encoding
    and status handling work together, not just in isolation."""

    def test_a_payload_lands_on_a_live_http_server(self) -> None:
        received: list[bytes] = []

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server's spelling
                length = int(self.headers.get("Content-Length", "0"))
                received.append(self.rfile.read(length))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *args: Any) -> None:  # silence the test output
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            action = _action(f"http://127.0.0.1:{port}/hook", on="all")
            outcomes = dispatch(_result("failed", ("critical",)), [action])
            assert outcomes[0].delivered is True
            assert outcomes[0].status_code == 200
            assert len(received) == 1
            payload = json.loads(received[0])
            assert payload["run_id"] == "run-test"
            assert payload["counts"]["by_severity"]["critical"] == 1
        finally:
            server.shutdown()
            server.server_close()


class TestCliWiring:
    """`dqt profile` fires the configured actions and leaves the exit code
    alone: delivery is not a data-quality finding."""

    def test_profile_delivers_the_configured_alert(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        received: list[bytes] = []

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                received.append(self.rfile.read(length))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *args: Any) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            import sqlite3

            database = tmp_path / "shop.db"
            connection = sqlite3.connect(database)
            connection.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
            connection.execute("INSERT INTO t VALUES (1, 'a')")
            connection.commit()
            connection.close()

            config_file = tmp_path / "config.json"
            config_file.write_text(
                json.dumps(
                    {
                        "connection_id": "cli",
                        "actions": [
                            {
                                "name": "local",
                                "url": f"http://127.0.0.1:{port}/hook",
                                "on": "all",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            from dqt import cli

            monkeypatch.setattr(
                "sys.argv",
                [
                    "dqt",
                    "profile",
                    "--dsn",
                    f"sqlite:///{database}",
                    "--config",
                    str(config_file),
                    "--store",
                    str(tmp_path / "runs.db"),
                    "--report-dir",
                    str(tmp_path),
                ],
            )
            with pytest.raises(SystemExit) as raised:
                cli.main()

            assert raised.value.code == 0, "a clean run with a delivered alert exits 0"
            assert len(received) == 1
            payload = json.loads(received[0])
            assert payload["status"] == "success"
        finally:
            server.shutdown()
            server.server_close()
