"""A cautious scenario estimate, not a calibrated prediction or token conversion."""

import math
from dataclasses import dataclass

from .models import Account, Window


@dataclass(frozen=True)
class Estimate:
    minutes: int | None
    reason: str
    intervals: int = 0


def estimate(
    account: Account, window: Window, samples: list[tuple[float, float, float]], now: float
) -> Estimate:
    if not account.fresh(now):
        return Estimate(None, "Needs a fresh observation")
    if window.used is None or window.resets_at is None or window.resets_at <= now:
        return Estimate(None, "Needs a valid reset time")
    if window.used >= 95:
        return Estimate(0, "Inside the 5% safety margin")
    segment = []
    for sample in samples:
        at, used, reset = sample
        if at > now or reset != window.resets_at:
            segment = []
            continue
        if segment and (used < segment[-1][1] or at - segment[-1][0] > 900):
            segment = []  # reset/coupon use, dropped usage, or a gap: start over
        segment.append(sample)
    if len(segment) < 7 or segment[-1][0] - segment[0][0] < 1800:
        return Estimate(None, "Collecting samples · needs 30 min and 7 readings")
    if now - segment[-1][0] > 300 or abs(segment[-1][0] - account.observed_at) > 2:
        return Estimate(None, "Needs a fresh observation")
    rates = [(b[1] - a[1]) / ((b[0] - a[0]) / 60) for a, b in zip(segment, segment[1:]) if b[0] - a[0] >= 30]
    positive = sorted(r for r in rates if r > 0)
    if len(positive) < 3 or segment[-1][1] - segment[0][1] < 2:
        return Estimate(None, "Not enough usage-growth samples")
    # Ignore idle intervals when deriving the conservative consumption scenario.
    p90 = positive[math.ceil(len(positive) * 0.9) - 1]
    recent = max(rates[-3:])
    rate = max(p90, recent) * 1.25
    remaining = max(0, 95 - window.used)
    minutes = max(0, remaining / rate - (now - account.observed_at) / 60)
    reset_minutes = (window.resets_at - now) / 60
    if minutes >= reset_minutes:
        return Estimate(None, "Would outlast the reset · not estimated", len(rates))
    return Estimate(
        math.floor(minutes), "Assumes the recent work pattern continues · conservative", len(rates)
    )
