"""Closed M1 signals shared between retrospective review and prospective research."""

import math
from statistics import mean, median, pstdev

VERSION = "rebound-watch-m1-v1"


def candles(minutes, cutoff, size=25):
    return [
        dict(time=b.time, open=b.open, high=b.high, low=b.low, close=b.close)
        for b in [x for x in minutes if x.time + 60 <= cutoff][-size:]
    ]


def window(bars, cutoff, size):
    b = [v for v in bars if v["time"] + 60 <= cutoff][-size:]
    if len(b) != size or b[-1]["time"] + 60 != cutoff:
        return None
    if any(y["time"] - x["time"] != 60 for x, y in zip(b, b[1:])):
        return None
    for v in b:
        if not all(
            isinstance(v[k], (int, float)) and math.isfinite(v[k]) and v[k] > 0
            for k in ("open", "high", "low", "close")
        ):
            return None
        if (
            not v["low"]
            <= min(v["open"], v["close"])
            <= max(v["open"], v["close"])
            <= v["high"]
        ):
            return None
    return b


def watch(bars, cutoff):
    """Necessary S2 band excursion and S5 impulse one minute ahead."""
    b = window(bars, cutoff, 24)
    if not b:
        return None
    scale = median(
        max(y["high"], x["close"]) - min(y["low"], x["close"])
        for x, y in zip(b[:20], b[1:21])
    )
    impulse = b[-1]["close"] - b[-4]["close"]
    closes = [v["close"] for v in b[-20:]]
    delta = closes[-1] - mean(closes)
    if (
        scale > 0
        and 1.5 * scale <= abs(impulse) <= 4 * scale
        and delta * impulse > 0
        and abs(delta) > 2 * pstdev(closes)
    ):
        return "UP" if delta < 0 else "DOWN"
    return None


def rebound(bars, cutoff):
    """Last two closed bars must recover half the adverse excursion and hold."""
    b = window(bars, cutoff, 23)
    if not b:
        return None
    base = b[:-2]
    scale = median(
        max(y["high"], x["close"]) - min(y["low"], x["close"])
        for x, y in zip(base, base[1:])
    )
    if scale <= 0:
        return None
    a, z = b[-2:]
    result = {"rebound": None}
    anchor = base[-1]["close"]
    for sign, side in [(1, "UP"), (-1, "DOWN")]:
        edge = min(a["low"], z["low"]) if sign == 1 else max(a["high"], z["high"])
        drop = sign * (anchor - edge)
        recovery = sign * (z["close"] - edge)
        giveback = z["high"] - z["close"] if sign == 1 else z["close"] - z["low"]
        if (
            drop >= scale
            and sign * (anchor - a["close"]) > 0
            and sign * (z["close"] - a["close"]) > 0
            and recovery >= drop / 2
            and giveback <= recovery / 3
        ):
            result["rebound"] = side
    return result


def reconstruct(db, row, prices, now):
    """Keep observed attempts and use paired historical opens for missing legs."""
    from services.otc_strategies_live import evaluate_cycle

    symbol, entry = row["symbol"], row["entry_at"]
    history = {
        (symbol, t): price
        for t, price in db.execute(
            """SELECT time,open FROM bars WHERE symbol=? AND time BETWEEN ? AND ?
            AND source='otcharts_history' AND revisions=0 AND time+60<=?""",
            (symbol, entry, entry + 240, now),
        )
        if isinstance(price, (float, int)) and math.isfinite(price) and price > 0
    }
    attempts, evidence = [], []
    for i in range(4):
        start = entry + 60 * i
        keys = [(symbol, start), (symbol, start + 60)]
        ticks = all(k in prices for k in keys)
        source = prices if ticks else history
        _, _, outcome = evaluate_cycle(
            dict(row, entry_at=start), source, now, max_attempts=1
        )
        attempts.append(outcome)
        evidence.append(
            dict(
                source="ticks" if ticks else "history",
                at=start,
                prices=[source.get(k) for k in keys],
                result=outcome,
            )
        )
        if outcome != "LOSS":
            break
    return attempts, evidence, outcome
