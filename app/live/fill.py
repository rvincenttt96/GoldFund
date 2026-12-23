from __future__ import annotations


def nudge_limit_price(
    *,
    side: str,
    base: int,
    low: int,
    high: int,
    attempt: int,
    steps: int = 4,
) -> int:
    """Walk limit toward the aggressive band edge so resting orders eventually fill.

    attempt 0 keeps ``base`` (clamped). Later attempts move buy → high / sell → low.
    """
    low_i = int(low)
    high_i = int(high)
    if high_i < low_i:
        low_i, high_i = high_i, low_i
    base_i = max(low_i, min(high_i, int(base)))
    if high_i <= low_i:
        return base_i
    steps_i = max(1, int(steps))
    frac = min(1.0, max(0, int(attempt)) / float(steps_i))
    if side == "buy":
        return int(round(base_i + (high_i - base_i) * frac))
    if side == "sell":
        return int(round(base_i - (base_i - low_i) * frac))
    raise ValueError(f"unsupported side: {side}")
