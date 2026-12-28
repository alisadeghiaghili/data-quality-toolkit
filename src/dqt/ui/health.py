"""
dqt.ui.health
=============

The pure helpers behind the JSON health-report contract.

An external uptime monitor probes a JSON endpoint and parses a compact
contract: an envelope of ``status``, ``totalDuration`` and ``entries``;
durations as ``HH:MM:SS.fffffff`` strings measured with a monotonic clock;
and the three status strings ``Healthy``, ``Degraded``, ``Unhealthy``, where
the envelope publishes the worst result of the checks it includes.  This
module holds the parts of that contract that are pure decisions --
formatting, folding, timestamp ages -- so the store-backed report assembly
in :mod:`dqt.ui.api` owns all the I/O and the contract itself is testable
without a database.

The endpoint that publishes the report is ``/health/ready``: HTTP 200 for
Healthy and Degraded, 503 for Unhealthy, UTF-8 JSON on both -- the
contract's rule being that the default parser can read JSON reports on
non-success responses too.

Example::

    from dqt.ui.health import HEALTHY, UNHEALTHY, format_duration, worst_status

    worst_status([HEALTHY, UNHEALTHY])   # -> "Unhealthy"
    format_duration(1.5)                 # -> "00:00:01.5000000"
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime

__all__ = [
    "DEGRADED",
    "HEALTHY",
    "UNHEALTHY",
    "age_hours",
    "format_duration",
    "parse_started_at",
    "worst_status",
]

#: The three status strings the contract publishes. Explicit strings, per the
#: guide ("use explicit strings, not enum numbers").
HEALTHY = "Healthy"
DEGRADED = "Degraded"
UNHEALTHY = "Unhealthy"

#: How bad each status is, lowest first. Anything absent from this mapping is
#: treated as worse than everything in it: an unknown status is never healthy.
_SEVERITY: dict[str, int] = {HEALTHY: 0, DEGRADED: 1, UNHEALTHY: 2}


def format_duration(seconds: float) -> str:
    """Render an elapsed time as the contract's duration string.

    The format is ``hours:minutes:seconds`` with a dot and up to seven
    fractional digits -- ``"00:00:00.0120000"``. The guide forbids sending
    milliseconds as a JSON number or an ISO 8601 duration, so the conversion
    goes through integer units of 10^-7 seconds (deci-microseconds): a float
    rendered straight to a string carries binary dust (``0.012`` is not
    exactly ``0.012``) into a field a parser may compare digit for digit, and
    seven fractional digits reach one tenth of a microsecond -- a whole
    microsecond count would only fill six of the seven places.

    Args:
        seconds: Elapsed time, typically a :func:`time.perf_counter` delta.
            Negative values are not a thing a monotonic clock produces; the
            formatter does not invent a policy for them.

    Returns:
        The duration string, hours never wrapping into days.

    Example:
        assert format_duration(3661.5) == "01:01:01.5000000"
    """
    units = round(seconds * 10_000_000)
    hours, rest = divmod(units, 36_000_000_000)
    minutes, rest = divmod(rest, 600_000_000)
    whole_seconds, fraction = divmod(rest, 10_000_000)
    return f"{hours:02d}:{minutes:02d}:{whole_seconds:02d}.{fraction:07d}"


def worst_status(statuses: Iterable[str]) -> str:
    """Fold check statuses into the one status the envelope publishes.

    The guide: "Publish the worst result of the included checks." An unknown
    status counts as worse than the known ones -- a report that cannot
    recognise a state must never report that state as healthy. An empty
    sequence is vacuously :data:`HEALTHY`: nothing was checked, nothing
    failed.

    Args:
        statuses: The per-check status strings.

    Returns:
        The worst status present, or :data:`HEALTHY` when there are none.

    Example:
        assert worst_status([HEALTHY, DEGRADED]) == DEGRADED
    """
    worst = _SEVERITY[HEALTHY]
    for status in statuses:
        rank = _SEVERITY.get(status)
        if rank is None:
            return UNHEALTHY
        worst = max(worst, rank)
    return next(name for name, rank in _SEVERITY.items() if rank == worst)


def parse_started_at(value: str) -> datetime:
    """Read a stored timestamp as an aware UTC datetime.

    The store writes aware UTC (``datetime.isoformat()`` of an aware value),
    so the common path carries the offset. A naive timestamp is read as UTC
    rather than local time: a health report that mixed an aware clock with a
    naive one would raise ``TypeError`` mid-poll, and silently shifting by
    the machine's offset would age every run by the wrong amount on a
    machine that is not on UTC.

    Args:
        value: The stored ISO 8601 string.

    Returns:
        The timestamp, always timezone-aware.

    Raises:
        ValueError: If the string is not a timestamp at all. A corrupt row
            must not crash the endpoint; the caller reports it instead.

    Example:
        assert parse_started_at("2026-12-28T10:00:00").tzinfo is UTC
    """
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def age_hours(started: datetime, now: datetime) -> float:
    """The hours between two aware instants, newest-relative.

    A negative result is clock skew, reported as-is: the caller compares the
    age against its window and decides, rather than the helper clamping a
    wrong clock into looking right.

    Args:
        started: When the run started (aware).
        now: The reference instant (aware).

    Returns:
        Elapsed hours; negative when *started* is after *now*.

    Example:
        assert age_hours(started, started) == 0.0
    """
    return (now - started).total_seconds() / 3600.0
