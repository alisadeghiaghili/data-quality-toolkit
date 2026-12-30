"""
Statistical anomaly detection over stored metric history (parity DQT-14).

The monitoring facet answers "how far did this metric move since the last
run". This module answers the distributional question a DBA with months of
history actually asks: *is today's value out of family with the last
``window_size`` runs?* It is the ``G5 = 9`` parity half against Deequ's
``MetricsRepository`` strategies and Elementary's training-window z-score /
seasonality -- implemented on 100% stdlib :mod:`statistics`, because "a new
third-party dependency just in case" is a repo rule and a control band does
not need scipy.

**The judges are pure.** Each takes a baseline sequence and the current
value and returns a :class:`JudgeResult` -- no store, no clock, no I/O -- so
every number below is testable by hand and a wrong seed is a wrong test, not
a hidden state. The store-wired layer that turns verdicts into issues lives
in :func:`dqt.sql.monitoring.anomaly_issues`.

**The zero-spread guard is the part that must not lie.** A flat history has
stdev (or MAD) of zero, so ``k * spread`` is zero and a naive band would flag
*any* move -- including a zero move against floating-point noise. The guard
replaces the band with ``tolerance`` when the spread is zero: any move past
the tolerance flags, a zero move passes, and a ``ZeroDivisionError`` is
structurally impossible rather than caught.

**The robust strategies exist because a spike widens a z band.** One
corrupted historical observation moves the mean and inflates the stdev, so a
genuine fall afterwards can slip under the widened band. The median barely
moves and the MAD stays at zero, so ``mad`` still flags the fall. The test
suite proves exactly that pairing.

**``weekday_seasonal`` compares a run against its own weekday.** A weekend
dip is normal; the same dip on a Tuesday is not. The judge filters the
baseline to the current run's weekday and needs ``min_history_runs`` of
*that* weekday -- fewer is silence (``insufficient_weekday_history``), the
same honesty rule as the global one, applied per weekday.

**``relative_rate`` reads ``k`` as a relative bound, and a fall is bounded.**
The rate is ``|x_t - x_{t-1}| / max(|x_{t-1}|, eps)``; for non-negative
values a *fall* can never exceed 1.0, so ``fall_only`` under the default
``k=3`` never fires -- lower ``k`` (0.5 = "more than a 50% drop") or use
``"both"``. This is documented in :class:`~dqt.common.models.AnomalyConfig`
rather than hidden, because a detector that silently never fires is worse
than one that fires rarely.
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

#: The smallest denominator :func:`relative_rate_verdict` will divide by. A
#: previous value of zero would otherwise be a ZeroDivisionError; eps makes
#: the rate enormous (any rise from zero is flagged) instead of crashing.
_EPS = 1e-9

Direction = Literal["fall_only", "rise_only", "both"]


@dataclass(frozen=True, slots=True)
class JudgeResult:
    """One strategy's verdict on one value against one baseline.

    Attributes:
        anomaly: Whether the value is outside the band in the allowed
            direction(s). ``False`` covers "inside the band", "no spread and
            no move past tolerance", *and* "not enough history" -- the
            ``reason`` says which.
        center: The band's center (mean / median / EWMA / previous value),
            or ``None`` when there was not enough history to compute one.
        threshold: The half-width actually applied -- ``k * spread``, or
            ``tolerance`` when the spread was zero, or ``k * |prev|`` for
            the relative rate. ``None`` when no band was computed.
        reason: A short machine-readable tag -- ``"z-score band"``,
            ``"zero-variance tolerance"``, ``"insufficient_points"``,
            ``"insufficient_weekday_history"``, ``"relative rate"`` -- so an
            issue's evidence says *why* the band was what it was.

    Example:
        result = JudgeResult(True, 0.85, 0.11, "z-score band")
    """

    anomaly: bool
    center: float | None
    threshold: float | None
    reason: str


def _deviation_anomaly(
    center: float, threshold: float, current: float, direction: Direction
) -> bool:
    """Decide whether *current* is outside ``center +/- threshold`` by direction.

    A fall is ``current < center - threshold``; a rise is
    ``current > center + threshold``. ``fall_only`` reports falls (cleaner
    data never alerts), ``rise_only`` reports rises, ``both`` reports either.

    Args:
        center: The band's center.
        threshold: The half-width (already guard-adjusted).
        current: The value being judged.
        direction: Which side(s) count as an anomaly.

    Returns:
        Whether the value is an anomaly in the allowed direction(s).

    Example:
        assert _deviation_anomaly(1.0, 0.1, 0.5, "fall_only") is True
        assert _deviation_anomaly(1.0, 0.1, 1.5, "fall_only") is False
    """
    fall = current < center - threshold
    rise = current > center + threshold
    if direction == "fall_only":
        return fall
    if direction == "rise_only":
        return rise
    return fall or rise


def _banded_verdict(
    center: float,
    spread: float,
    current: float,
    *,
    k: float,
    tolerance: float,
    direction: Direction,
    band_reason: str,
) -> JudgeResult:
    """Build the verdict shared by z-score, MAD and EWMA.

    Args:
        center: The band's center.
        spread: The measured spread (stdev, scaled MAD, or stdev of the
            baseline for EWMA); zero triggers the tolerance guard.
        current: The value being judged.
        k: The band multiplier.
        tolerance: The floor applied when *spread* is zero.
        direction: Which side(s) count as an anomaly.
        band_reason: The ``reason`` tag for the non-zero-spread case.

    Returns:
        The :class:`JudgeResult`.

    Example:
        verdict = _banded_verdict(1.0, 0.0, 0.5, k=3, tolerance=0.0,
                                  direction="fall_only", band_reason="z-score band")
    """
    if spread == 0.0:
        return JudgeResult(
            _deviation_anomaly(center, tolerance, current, direction),
            center,
            tolerance,
            "zero-variance tolerance",
        )
    threshold = k * spread
    return JudgeResult(
        _deviation_anomaly(center, threshold, current, direction),
        center,
        threshold,
        band_reason,
    )


def z_score_verdict(
    baseline: Sequence[float],
    current: float,
    *,
    k: float,
    tolerance: float,
    direction: Direction,
) -> JudgeResult:
    """Judge *current* against ``mean(baseline) +/- k * stdev(baseline)``.

    The stdev is the *sample* stdev (``statistics.stdev``, n-1), matching the
    "sample_stdev" the parity task names. Fewer than two observations have no
    spread to speak of and are reported as insufficient rather than given a
    zero band that would flag everything.

    Args:
        baseline: The prior observations (any order; mean and stdev are
            order-independent).
        current: The value being judged.
        k: The band multiplier.
        tolerance: The floor when the baseline is flat (stdev zero).
        direction: Which side(s) count as an anomaly.

    Returns:
        The :class:`JudgeResult`.

    Example:
        verdict = z_score_verdict([0.9, 0.8, 0.9, 0.8], 0.5, k=2,
                                  tolerance=0.0, direction="fall_only")
        assert verdict.anomaly is True
    """
    if len(baseline) < 2:
        return JudgeResult(False, None, None, "insufficient_points")
    center = statistics.mean(baseline)
    spread = statistics.stdev(baseline)
    return _banded_verdict(
        center,
        spread,
        current,
        k=k,
        tolerance=tolerance,
        direction=direction,
        band_reason="z-score band",
    )


def mad_verdict(
    baseline: Sequence[float],
    current: float,
    *,
    k: float,
    tolerance: float,
    direction: Direction,
) -> JudgeResult:
    """Judge *current* against ``median +/- k * 1.4826 * MAD(baseline)``.

    The median absolute deviation, scaled by 1.4826 so it estimates the same
    spread as a stdev for normal data. This is the strategy a single
    corrupted historical observation does not blind: the spike moves the
    median by at most half the baseline and leaves the MAD at (or near) zero,
    so a genuine fall afterwards is still flagged -- while the same spike
    inflates a z-score's band enough to let the fall through.

    Args:
        baseline: The prior observations.
        current: The value being judged.
        k: The band multiplier.
        tolerance: The floor when the MAD is zero (the common case for a
            mostly-flat history).
        direction: Which side(s) count as an anomaly.

    Returns:
        The :class:`JudgeResult`.

    Example:
        verdict = mad_verdict([1.0, 1.0, 1.0, 5.0], 0.9, k=3,
                              tolerance=0.0, direction="fall_only")
        assert verdict.anomaly is True
    """
    if len(baseline) < 2:
        return JudgeResult(False, None, None, "insufficient_points")
    center = statistics.median(baseline)
    mad = statistics.median([abs(x - center) for x in baseline])
    spread = 1.4826 * mad
    return _banded_verdict(
        center,
        spread,
        current,
        k=k,
        tolerance=tolerance,
        direction=direction,
        band_reason="mad band",
    )


def ewma_verdict(
    baseline: Sequence[float],
    current: float,
    *,
    k: float,
    alpha: float,
    tolerance: float,
    direction: Direction,
) -> JudgeResult:
    """Judge *current* against an exponentially weighted moving average.

    The center is the EWMA over *baseline* iterated **oldest to newest**
    (``ewma = alpha * x + (1 - alpha) * ewma``, seeded with the first
    observation), so recent runs weigh more than old ones. The band is
    ``k * stdev(baseline)`` -- the same spread scale as the z-score, with the
    zero-spread tolerance guard. The caller passes the baseline oldest-first;
    an order-dependent center is the one thing here that is not symmetric.

    Args:
        baseline: The prior observations, oldest first.
        current: The value being judged.
        k: The band multiplier.
        alpha: The EWMA smoothing factor, in ``(0, 1]``.
        tolerance: The floor when the baseline is flat.
        direction: Which side(s) count as an anomaly.

    Returns:
        The :class:`JudgeResult`.

    Example:
        verdict = ewma_verdict([10.0, 10.0, 10.0, 4.0], 8.2, k=2, alpha=0.3,
                               tolerance=0.0, direction="fall_only")
        assert verdict.center == 8.2
    """
    if len(baseline) < 2:
        return JudgeResult(False, None, None, "insufficient_points")
    center = baseline[0]
    for value in baseline[1:]:
        center = alpha * value + (1 - alpha) * center
    spread = statistics.stdev(baseline)
    return _banded_verdict(
        center,
        spread,
        current,
        k=k,
        tolerance=tolerance,
        direction=direction,
        band_reason="ewma band",
    )


def relative_rate_verdict(
    baseline: Sequence[float],
    current: float,
    *,
    k: float,
    direction: Direction,
    eps: float = _EPS,
) -> JudgeResult:
    """Judge *current* against the rate of change since the last run.

    The rate is ``|current - prev| / max(|prev|, eps)`` where *prev* is the
    most recent baseline observation; an anomaly is a rate past ``k`` in the
    allowed direction(s). ``k`` is therefore a *relative* bound (a fraction),
    not a spread multiplier -- and because a non-negative fall can never
    exceed a rate of 1.0, ``fall_only`` under the default ``k=3`` never
    fires; that is documented in :class:`~dqt.common.models.AnomalyConfig`
    rather than hidden. *eps* keeps a zero previous value from dividing by
    zero: any rise from zero is then enormous and flagged, not crashed on.

    Args:
        baseline: The prior observations, oldest first; only the last is read.
        current: The value being judged.
        k: The maximum permitted relative change.
        direction: Which side(s) count as an anomaly.
        eps: The smallest denominator; defaults to 1e-9.

    Returns:
        The :class:`JudgeResult`.

    Example:
        verdict = relative_rate_verdict([100.0, 100.0], 1000.0, k=3,
                                        direction="both")
        assert verdict.anomaly is True
    """
    if len(baseline) < 1:
        return JudgeResult(False, None, None, "insufficient_points")
    prev = baseline[-1]
    denominator = max(abs(prev), eps)
    fall = (prev - current) / denominator > k
    rise = (current - prev) / denominator > k
    if direction == "fall_only":
        anomaly = fall
    elif direction == "rise_only":
        anomaly = rise
    else:
        anomaly = fall or rise
    return JudgeResult(anomaly, prev, k * denominator, "relative rate")


def weekday_seasonal_verdict(
    baseline: Sequence[tuple[int, float]],
    current: float,
    current_weekday: int,
    *,
    k: float,
    tolerance: float,
    direction: Direction,
    min_history_runs: int,
) -> JudgeResult:
    """Judge *current* against the runs of the *same weekday*.

    Each baseline entry is ``(weekday, value)`` using Python's
    ``datetime.weekday()`` (Monday=0 ... Sunday=6). The judge keeps the
    entries whose weekday matches *current_weekday* and applies the z-style
    band over that subset. Fewer than *min_history_runs* matching runs is
    silence (``insufficient_weekday_history``): a Tuesday compared against
    two Tuesdays is a verdict invented from two data points, which the
    honesty rule forbids even when the global history is long.

    Args:
        baseline: ``(weekday, value)`` pairs for the prior runs.
        current: The value being judged.
        current_weekday: The current run's ``weekday()``.
        k: The band multiplier over the weekday subset.
        tolerance: The floor when the subset is flat.
        direction: Which side(s) count as an anomaly.
        min_history_runs: The per-weekday silence threshold.

    Returns:
        The :class:`JudgeResult` over the weekday subset.

    Example:
        verdict = weekday_seasonal_verdict(
            [(1, 100.0), (1, 102.0), (1, 98.0)], 40.0, 1,
            k=2, tolerance=0.0, direction="fall_only", min_history_runs=3,
        )
        assert verdict.anomaly is True
    """
    matching = [value for weekday, value in baseline if weekday == current_weekday]
    if len(matching) < min_history_runs:
        return JudgeResult(False, None, None, "insufficient_weekday_history")
    return z_score_verdict(matching, current, k=k, tolerance=tolerance, direction=direction)
