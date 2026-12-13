"""
dqt.alerts
==========

Outbound notifications for completed runs — the human-facing half of the
exit-code contract.

A CI pipeline branches on ``dqt``'s exit code. A scheduled job has no one
watching it: when the 3am profile run comes back ``partial`` or the rules
find a ``critical``, somebody with a phone needs to know. That is what this
module is for. The design borrows from three places — Great Expectations'
checkpoint action catalog (the ``all``/``on_failure``/``on_critical_failure``/
``warning`` trigger conditions), elementary's alert routing (named actions,
per-action outcomes), and dqx's condition-gated actions (design study only:
its license forbids code reuse) — and is implemented stdlib-only
(:mod:`urllib.request`, :mod:`json`), because a webhook does not need a
library and "no new third-party dependencies just in case" is a repo rule.

The trigger ladder evaluates two facts about the :class:`PipelineResult`:
its ``status`` (did the run complete?) and its issues' severities (is the
data dirty?). ``on_failure`` is the status rung; ``on_critical_failure`` and
``warning`` widen it over the severity rungs. A rule *finding* never trips
``on_failure`` — a run whose stages all completed is not a failed run,
however dirty the data — which keeps "the machine broke" and "the data is
bad" as two different pages, as they should be.

Security rule: **a webhook URL is a credential.** Slack-style hooks embed a
token in the path; some internal endpoints carry userinfo. No error message,
log line, or outcome from this module ever contains the configured URL
whole — :func:`_mask_url` reduces it to scheme, host and ``/***``, and
exception text is sanitized by substitution as a second belt.

What v1 deliberately does not do, recorded so it is not mistaken for an
oversight: no cross-process suppression or grouping (a scheduled job is a
fresh process each run, and honest suppression needs durable state — the
RunStore's refuse-don't-migrate schema is the wrong home for it); no email;
no Slack/Teams-native card formats (both accept the plain JSON payload sent
here, whose ``text`` field renders in both); no retries (a failed delivery
is reported, and the run's exit code is unchanged — notification is not a
data-quality finding).

Example:
    from dqt.alerts import dispatch
    from dqt.common.models import ActionConfig

    action = ActionConfig(name="slack", url="https://hooks.example/x", on="all")
    outcomes = dispatch(result, [action])
    for outcome in outcomes:
        print(outcome.name, outcome.delivered, outcome.error)
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

from dqt.common.models import ActionConfig, PipelineResult

#: How many issues a payload names. AGENTS.md bounds issue evidence with
#: LIMIT for the database; a webhook payload is bounded the same way — a
#: payload must never materialise the whole violating set.
MAX_ISSUES_IN_PAYLOAD = 10

#: The delivery callable: (url, JSON body, timeout) -> HTTP status code.
#: Injectable so tests run against a fake or a localhost server, never the
#: real internet.
Transport = Callable[[str, bytes, float], int]

_SEVERITIES = ("info", "warning", "error", "critical")
_CRITICAL_RUNG = frozenset({"error", "critical"})
_WARNING_RUNG = frozenset({"warning", "error", "critical"})


@dataclass(frozen=True)
class AlertOutcome:
    """What became of one configured action during one dispatch.

    Attributes:
        name: The action's configured name.
        triggered: Whether the trigger condition fired. ``False`` means the
            action was evaluated and stayed quiet — not that anything failed.
        delivered: ``True`` on a 2xx response, ``False`` on any delivery
            failure, ``None`` when the action was not triggered and nothing
            was attempted.
        status_code: The HTTP status seen, when one was seen.
        error: A masked, human-readable failure description, or ``None``.
            Never contains the configured URL whole.

    Example:
        outcome = AlertOutcome("slack", True, True, 200, None)
        assert outcome.delivered is True
    """

    name: str
    triggered: bool
    delivered: bool | None
    status_code: int | None
    error: str | None


def _mask_url(url: str) -> str:
    """Reduce a URL to what is safe to print: scheme, host, and a marker.

    Everything after the host — the path (where Slack-style tokens live),
    the query, the fragment, and any userinfo — is dropped. The host
    survives because "delivery to hooks.slack.com failed" is a message a DBA
    can act on, while the token behind it is a credential.

    Args:
        url: The configured webhook URL, possibly unparseable.

    Returns:
        A masked form, or ``"<unparseable url>"`` when even the scheme and
        host cannot be recovered — in which case nothing about it is printed.

    Example:
        assert _mask_url("https://u:t@hooks.slack.com/services/A/B/C")
        == "https://hooks.slack.com/***"
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
    except ValueError:
        return "<unparseable url>"
    if not host:
        return "<masked url>"
    return f"{parts.scheme}://{host}/***"


def _default_transport(url: str, body: bytes, timeout: float) -> int:
    """POST the body to the URL with the standard library and return the status.

    Args:
        url: The webhook endpoint.
        body: The JSON payload, encoded.
        timeout: Per-delivery socket timeout in seconds.

    Returns:
        The HTTP status code of the response.

    Raises:
        urllib.error.HTTPError: For a 4xx/5xx response — :mod:`urllib`
            raises rather than returning, and :func:`_deliver` turns it into
            an outcome.
        urllib.error.URLError: For a connection-level failure.

    Example:
        status = _default_transport("https://example.com/hook", b"{}", 10.0)
    """
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return int(response.status)


def _trigger_fires(condition: str, result: PipelineResult) -> bool:
    """Evaluate one trigger condition against the run's two facts.

    Args:
        condition: One of the four closed ladder values.
        result: The completed run.

    Returns:
        Whether the action should fire.

    Example:
        assert _trigger_fires("all", result) is True
    """
    if condition == "all":
        return True
    severities = {issue.severity for issue in result.issues}
    if condition == "on_failure":
        return result.status != "success"
    if condition == "on_critical_failure":
        return result.status != "success" or bool(severities & _CRITICAL_RUNG)
    return result.status != "success" or bool(severities & _WARNING_RUNG)


def _summary_text(result: PipelineResult) -> str:
    """Build the readable one-liner the ``text`` field carries.

    Slack and Teams render ``text`` natively; a generic webhook consumer
    gets the structured fields. One line, bounded, naming the run, the
    status, the issue count with a severity breakdown, and the first issue.

    Args:
        result: The completed run.

    Returns:
        A single-line summary.

    Example:
        text = _summary_text(result)
        assert result.run_id in text
    """
    counts = dict.fromkeys(_SEVERITIES, 0)
    for issue in result.issues:
        counts[issue.severity] += 1
    text = (
        f"DQT [{result.status}] run {result.run_id} on {result.connection_id}: "
        f"{len(result.issues)} issue(s)"
    )
    if result.issues:
        breakdown = " / ".join(
            f"{counts[severity]} {severity}"
            for severity in ("critical", "error", "warning", "info")
        )
        text += f" ({breakdown}). First: {result.issues[0].message[:160]}"
    return text


def _build_payload(result: PipelineResult, action: ActionConfig) -> dict[str, object]:
    """Assemble the JSON body for one delivery.

    Structured fields for machine consumers, a ``text`` line for chat
    platforms, and a bounded ``issues`` list — never the whole violating
    set. The payload carries no credentials and no row-level evidence beyond
    what the issue messages already name.

    Args:
        result: The completed run.
        action: The action being fired (its condition is recorded as the
            ``trigger`` so the receiver knows why this arrived).

    Returns:
        A JSON-serialisable mapping.

    Example:
        payload = _build_payload(result, action)
        assert payload["source"] == "dqt"
    """
    counts = dict.fromkeys(_SEVERITIES, 0)
    for issue in result.issues:
        counts[issue.severity] += 1
    return {
        "source": "dqt",
        "dqt_version": result.dqt_version,
        "run_id": result.run_id,
        "connection_id": result.connection_id,
        "status": result.status,
        "trigger": action.on,
        "counts": {
            "issues": len(result.issues),
            "metrics": len(result.metrics),
            "tables": len(result.tables),
            "by_severity": counts,
        },
        "issues": [
            {
                "severity": issue.severity,
                "dimension": issue.dimension,
                "schema_name": issue.schema_name,
                "table_name": issue.table_name,
                "column_name": issue.column_name,
                "message": issue.message,
            }
            for issue in result.issues[:MAX_ISSUES_IN_PAYLOAD]
        ],
        "stage_errors": [
            {
                "stage": stage_error.stage,
                "message": stage_error.message,
                "exception_type": stage_error.exception_type,
            }
            for stage_error in result.stage_errors
        ],
        "text": _summary_text(result),
    }


def _deliver(
    action: ActionConfig, payload: dict[str, object], transport: Transport
) -> AlertOutcome:
    """Send one payload and turn whatever happens into an outcome.

    Args:
        action: The configured action.
        payload: The assembled body.
        transport: The delivery callable (injectable for tests).

    Returns:
        An :class:`AlertOutcome` — ``delivered`` is ``True`` only on a 2xx.
        Never raises: a broken action must not take the run, or the other
        actions, with it. Exception text is sanitized by substituting the
        configured URL with its masked form, so even a transport that embeds
        the URL in its exception cannot leak the credential through the
        outcome.

    Example:
        outcome = _deliver(action, payload, transport)
    """
    body = json.dumps(payload).encode("utf-8")
    masked = _mask_url(action.url)
    try:
        status = transport(action.url, body, action.timeout_seconds)
    except urllib.error.HTTPError as exc:
        return AlertOutcome(
            action.name, True, False, int(exc.code), f"HTTP {exc.code} from {masked}"
        )
    except Exception as exc:  # noqa: BLE001 — delivery is best-effort by design
        message = str(exc).replace(action.url, masked)
        return AlertOutcome(action.name, True, False, None, f"{type(exc).__name__}: {message}")
    if 200 <= status < 300:
        return AlertOutcome(action.name, True, True, status, None)
    return AlertOutcome(action.name, True, False, status, f"HTTP {status} from {masked}")


def dispatch(
    result: PipelineResult,
    actions: Sequence[ActionConfig],
    *,
    transport: Transport | None = None,
) -> list[AlertOutcome]:
    """Evaluate every action's trigger and deliver the ones that fire.

    The single entry point, called by the CLI after a run (and available to
    Python callers the same way :mod:`dqt.sql.cleansing` is: reachable,
    never by default). Each action is independent — one failing delivery
    becomes an outcome, not an exception, and does not stop the others.

    Args:
        result: The completed run whose actions are being evaluated.
        actions: The configured actions, in config order.
        transport: The delivery callable; defaults to the stdlib
            :mod:`urllib.request` POST. Injectable so tests run against a
            fake or a localhost server, never the real internet.

    Returns:
        One :class:`AlertOutcome` per action, in the same order.

    Example:
        outcomes = dispatch(result, [action])
        assert all(outcome.triggered for outcome in outcomes)
    """
    chosen: Transport = _default_transport if transport is None else transport
    outcomes: list[AlertOutcome] = []
    for action in actions:
        if not _trigger_fires(action.on, result):
            outcomes.append(AlertOutcome(action.name, False, None, None, None))
            continue
        outcomes.append(_deliver(action, _build_payload(result, action), chosen))
    return outcomes


__all__ = ["MAX_ISSUES_IN_PAYLOAD", "AlertOutcome", "dispatch"]
