"""A cautious scenario estimate, not a calibrated prediction or token conversion."""

import math
from dataclasses import dataclass

from .models import Account, Window, is_short_key

RESET_JITTER_S = 15.0  # upstream endpoints derive resets_at from remaining seconds, jittering by ~1-2s
REPLICA_JITTER_PT = 2.0  # upstream multi-replica lag (e.g. AGY ±0.9 pt) must not wipe the sample window


def _brief_duration(minutes: int) -> str:
    if minutes <= 0:
        return "<1m"
    hours, rem = divmod(minutes, 60)
    days, rem_h = divmod(hours, 24)
    if days > 0:
        return f"{days}d{rem_h}h"
    if hours > 0:
        return f"{hours}h{rem:02d}m"
    return f"{rem}m"


@dataclass(frozen=True)
class Estimate:
    minutes: int | None  # time to 100% used when before reset; None when unknown or reset comes first
    reason: str
    intervals: int = 0
    reset_first: bool = False
    burn_minutes: int | None = None  # raw time to 100% at recent pace even when reset comes first


def estimate(
    account: Account, window: Window, samples: list[tuple[float, float, float]], now: float
) -> Estimate:
    if not account.fresh(now):
        return Estimate(None, "Needs a fresh observation")
    if (
        window.used is not None
        and window.used >= 100
        and (window.resets_at is None or window.resets_at > now)
    ):
        return Estimate(0, "100% of the reported quota is used", burn_minutes=0)
    if window.used is None or window.resets_at is None or window.resets_at <= now:
        return Estimate(None, "Needs a valid reset time")

    segment: list[tuple[float, float, float]] = []
    peak = 0.0
    for at, used, reset in samples:
        if at > now or reset is None or abs(reset - window.resets_at) > RESET_JITTER_S:
            segment = []
            peak = 0.0
            continue
        if segment and (peak - used > REPLICA_JITTER_PT or at - segment[-1][0] > 900):
            segment = []  # reset/coupon drop or a >15m polling gap: start over
            peak = used
        else:
            peak = max(peak, used) if segment else used
        segment.append((at, peak, reset))

    if len(segment) < 5 or segment[-1][0] - segment[0][0] < 900:
        return Estimate(None, "Collecting samples · needs 15 min and 5 readings")
    if account.observed_at is None or abs(segment[-1][0] - account.observed_at) > 2:
        return Estimate(None, "Needs a fresh observation")

    total_growth = segment[-1][1] - segment[0][1]
    growth_steps = sum(1 for a, b in zip(segment, segment[1:]) if b[1] > a[1])
    if growth_steps < 2 or total_growth < 2:
        return Estimate(None, "Not enough usage-growth samples")
    plateau_s = 1800.0 if is_short_key(window.key) else 5400.0
    first_at_peak = next(t for t, u, _ in segment if u >= segment[-1][1])
    if segment[-1][0] - first_at_peak >= plateau_s:
        return Estimate(None, f"No usage growth in the last {int(plateau_s // 60)} min")

    # Measure burn over rolling 15m (5h window) or 30m (weekly window) spans instead of single 60s/5m polls,
    # eliminating both integer +1% step inflation and single-turn 60-second spike exaggeration.
    horizon_s = 900.0 if is_short_key(window.key) else 1800.0
    window_rates: list[float] = []
    for idx, (t1, u1, _) in enumerate(segment):
        anchor = None
        for j in range(idx - 1, -1, -1):
            if t1 - segment[j][0] >= horizon_s:
                anchor = segment[j]
                break
        if anchor is not None:
            window_rates.append((u1 - anchor[1]) / ((t1 - anchor[0]) / 60))
    if not window_rates:
        span_min = (segment[-1][0] - segment[0][0]) / 60
        window_rates.append(total_growth / span_min)

    positive = sorted(r for r in window_rates if r > 0)
    if not positive:
        return Estimate(None, "Not enough usage-growth samples")
    p90 = positive[math.ceil(len(positive) * 0.9) - 1]
    recent = window_rates[-1]
    rate = max(p90, recent) * 1.25
    age_minutes = (now - account.observed_at) / 60
    exhaust_minutes = max(0, (100 - window.used) / rate - age_minutes)
    burn_min = math.floor(exhaust_minutes)
    reset_minutes = (window.resets_at - now) / 60
    reset_first = exhaust_minutes > reset_minutes
    return Estimate(
        burn_min if not reset_first else None,
        f"Resets before burnout (~{_brief_duration(burn_min)} to 100% at recent pace)"
        if reset_first
        else "Rough time to 100% burned if recent pace continues",
        len(window_rates),
        reset_first,
        burn_min,
    )
