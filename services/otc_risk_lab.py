"""Prospective M1 loss-risk experiments, isolated from live decisions."""

import json
import math
import sqlite3
from collections import Counter, deque
from contextlib import closing
from datetime import datetime
from pathlib import Path
from statistics import mean, median, pstdev

from services.otc_live_policy import ACTIVE_METHODS, MSK, live_version
from services.otc_rebound import candles, window

VERSION = "risk-m1-v1"
TESTS = {
    "pressure": "Давление тиков",
    "impulse": "Продолжение импульса",
    "regime": "Режим пары",
    "combined": "Тики, часы и M5",
    "ml": "Модель риска",
}
LAB = "published-lab-v1.db"


class TickBuffer:
    def __init__(self):
        self.by_symbol = {}

    def add(self, tick, received):
        if not (
            0 <= received - tick.time <= 4
            and math.isfinite(tick.price)
            and tick.price > 0
        ):
            return
        q = self.by_symbol.setdefault(tick.symbol, deque(maxlen=256))
        if not q or tick.time > q[-1][0]:
            q.append((tick.time, received, tick.price))

    def freeze(self, symbol):
        return tuple(self.by_symbol.get(symbol, ()))


def pressure(ticks, observed, direction, selected=None):
    points = [
        (t, p)
        for t, received, p in ticks
        if observed - 40 <= t <= received <= observed
        and (selected is None or t >= selected)
    ]
    if (
        len(points) < 30
        or points[0][0] > observed - 36
        or observed - points[-1][0] > 3
        or any(not 0 < b[0] - a[0] <= 4 for a, b in zip(points, points[1:]))
    ):
        return None
    sign = 1 if direction == "UP" else -1
    changes = [sign * (b[1] - a[1]) for a, b in zip(points, points[1:])]
    path = sum(map(abs, changes))
    moves = sum(x != 0 for x in changes)
    if not path or moves < 8:
        return None
    mid = min(points, key=lambda b: abs(b[0] - observed + 20))
    start, end = points[0], points[-1]
    first = sign * (mid[1] - start[1]) / (mid[0] - start[0])
    last = sign * (end[1] - mid[1]) / (end[0] - mid[0])
    adverse = sum(x < 0 for x in changes) / moves
    efficiency = sum(changes) / path
    return dict(
        n=len(points),
        last_at=end[0],
        adverse=adverse,
        efficiency=efficiency,
        speed=last,
        acceleration=last - first,
        flagged=adverse >= 0.6 and efficiency < 0 and last < 0,
    )


def dynamics(minutes, cutoff, direction):
    bars = window(candles(minutes, cutoff, 61), cutoff, 61)
    if not bars:
        return None
    closes = [r["close"] for r in bars]
    ranges = [
        max(a["close"], b["high"]) - min(a["close"], b["low"])
        for a, b in zip(bars, bars[1:])
    ]
    scale = median(ranges[:-10])
    path = sum(abs(b - a) for a, b in zip(closes[-31:-1], closes[-30:]))
    if scale <= 0 or path <= 0:
        return None
    sign = 1 if direction == "UP" else -1
    m5, m15, m30 = [sign * (closes[-1] - closes[-1 - n]) / scale for n in (5, 15, 30)]
    expansion = mean(ranges[-10:]) / scale
    efficiency = m30 * scale / path
    return dict(
        m5=m5,
        m15=m15,
        m30=m30,
        expansion=expansion,
        efficiency=efficiency,
        impulse=m5 <= -2 and m15 <= -3 and m30 < 0,
        regime=expansion >= 1.5 and efficiency <= -0.25,
    )


def vector(data, direction):
    dmi = data.get("dmi")
    if not dmi:
        return None
    v = [data.get(k) for k in ("body", "wick", "volatility_pct")] + [
        dmi.get("adx"),
        (dmi["plus"] - dmi["minus"]) * (1 if direction == "UP" else -1),
    ]
    if all(isinstance(z, (int, float)) and math.isfinite(z) for z in v):
        return v


def standardized(x, model):
    return [1.0] + [
        max(-4, min(4, (v - m) / s))
        for v, m, s in zip(x, model["mean"], model["scale"])
    ]


def probability(x, weights):
    return 1 / (
        1 + math.exp(-max(-30, min(30, sum(a * b for a, b in zip(x, weights)))))
    )


def fit(samples):
    # Small ridge logistic model. Keep the 80th percentile fixed for the next day.
    losses = sum(y for _, y in samples)
    model = dict(n=len(samples), losses=losses)
    if len(samples) < 300 or min(losses, len(samples) - losses) < 20:
        return model
    cols = list(zip(*(x for x, _ in samples)))
    model.update(mean=list(map(mean, cols)), scale=[pstdev(col) or 1 for col in cols])
    rows = [(standardized(x, model), y) for x, y in samples]
    weights = [math.log(losses / (len(rows) - losses))] + [0.0] * len(cols)
    for _ in range(60):
        grad = [0.0] * len(weights)
        for x, y in rows:
            err = probability(x, weights) - y
            for i, v in enumerate(x):
                grad[i] += v * err
        weights = [
            w - 0.6 * (g / len(rows) + (0.04 * w if i else 0))
            for i, (w, g) in enumerate(zip(weights, grad))
        ]
    scores = sorted(probability(x, weights) for x, _ in rows)
    model.update(weights=weights, threshold=scores[int(len(rows) * 0.8)])
    return model


def midnight(t):
    return (
        datetime.fromtimestamp(t, MSK)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .timestamp()
    )


def paired(root, start, end, training=False):
    live = Path(root) / "data/community-live.db"
    if not live.is_file():
        return []
    with closing(sqlite3.connect(live.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute(
            "ATTACH DATABASE ? AS lab",
            ((live.parent / LAB).resolve().as_uri() + "?mode=ro",),
        )
        rows = db.execute(
            """SELECT s.*,o.payload FROM signals s LEFT JOIN lab.observations o ON s.id=o.signal_id
         WHERE s.seconds=60 AND s.expires_at=s.entry_at+240 AND s.sent_at>=? AND s.sent_at<?
         ORDER BY s.sent_at,s.id""",
            (start, end),
        ).fetchall()
    unique = {}
    for r in rows:
        if r["strategy"] not in ACTIVE_METHODS or r["version"] != live_version(
            r["strategy"]
        ):
            continue
        key = (r["symbol"], r["entry_at"], r["direction"])
        if key in unique:
            if unique[key]["outcome"] != r["outcome"]:
                unique[key]["outcome"] = "UNKNOWN"
            continue
        data = json.loads(r["payload"] or "{}")
        if (
            data.get("asof") != r["entry_at"] - 60
            or not r["entry_at"] - 60
            <= data.get("observed", 0)
            <= r["sent_at"]
            < r["entry_at"]
        ):
            data = {}
        unique[key] = dict(r, data=data)
    result = []
    for r in unique.values():
        if training:
            if (
                r["outcome"] not in ("WIN", "LOSS")
                or not r["resolved_at"]
                or r["resolved_at"] >= end
                or r["expires_at"] >= end
            ):
                continue
            x = vector(r["data"], r["direction"])
            if x is not None:
                result.append((x, int(r["outcome"] == "LOSS")))
        else:
            result.append(r)
    return result


def daily_model(path, observed):
    day = midnight(observed)
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        row = db.execute(
            "SELECT payload FROM risk_models WHERE day=? AND version=?", (day, VERSION)
        ).fetchone()
        if row:
            return json.loads(row[0])
        model = fit(paired(path.parent.parent, day - 30 * 86400, day, True))
        db.execute(
            "INSERT OR IGNORE INTO risk_models VALUES(?,?,?)",
            (day, VERSION, json.dumps(model, allow_nan=False)),
        )
        return json.loads(
            db.execute(
                "SELECT payload FROM risk_models WHERE day=? AND version=?",
                (day, VERSION),
            ).fetchone()[0]
        )


def assess(data, entry, direction, minutes, ticks, model):
    tick = pressure(
        ticks,
        data["observed"],
        direction,
        data["observed"] - data["tenure"] if data.get("tenure") is not None else None,
    )
    dyn = dynamics(minutes, entry - 60, direction)
    flags = dict.fromkeys(TESTS)
    if tick:
        flags["pressure"] = tick["flagged"]
        if data.get("trend") is not None:
            flags["combined"] = (
                sum(
                    (
                        tick["flagged"],
                        not data["trend"],
                        datetime.fromtimestamp(entry, MSK).hour in (11, 16, 19),
                    )
                )
                >= 2
            )
    if dyn:
        flags.update(impulse=dyn["impulse"], regime=dyn["regime"])
    x = vector(data, direction)
    score = None
    if x and "weights" in model:
        score = probability(standardized(x, model), model["weights"])
        flags["ml"] = score > model["threshold"]
    return dict(
        version=VERSION,
        ticks=tick,
        dynamics=dyn,
        flags=flags,
        score=score,
        day=midnight(data["observed"]),
    )


def describe(group):
    from services.otc_consensus_refinement import money

    c = Counter(r["outcome"] for r in group)
    n = c["WIN"] + c["LOSS"]
    wr = f"{100 * c['WIN'] / n:.1f}%" if n else "—"
    net = 0
    first = Counter()
    for r in group:
        attempts = json.loads(r["attempts_json"] or "[]")
        if attempts:
            first[attempts[0]] += 1
        if r["outcome"] in ("WIN", "LOSS", "DRAW"):
            net += money(attempts, 92, 4)[0]
    return (
        f"{wr} · ✅{c['WIN']} ❌{c['LOSS']} ➖{c['DRAW']} ⏳{c['PENDING']} ❔{c['UNKNOWN']}\n"
        f"Первый ✅{first['WIN']} ❌{first['LOSS']} · {net:+.2f} ₽"
    )


def report(root, now=None):
    import time

    now = time.time() if now is None else now
    path = Path(root) / "data" / LAB
    if not path.is_file():
        return "Сбор ещё не начался."
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        epoch = db.execute("SELECT started FROM epoch WHERE id=3").fetchone()
        if not epoch:
            return "Сбор ещё не начался."
        model = db.execute(
            "SELECT payload FROM risk_models WHERE day=? AND version=?",
            (midnight(now), VERSION),
        ).fetchone()
    rows = paired(root, epoch[0], now)
    lines = [
        f"📉 Риск полного проигрыша · M1 ×4\nС {datetime.fromtimestamp(epoch[0], MSK):%d.%m %H:%M} МСК · только фон",
        f"Основа · {len(rows)} уникальных входов\n" + describe(rows),
    ]
    for key, label in TESTS.items():
        usable = []
        kept = []
        skipped = []
        for r in rows:
            evidence = r["data"].get("risk", {})
            flag = evidence.get("flags", {}).get(key)
            if evidence.get("version") != VERSION or not isinstance(flag, bool):
                continue
            usable.append(r)
            (skipped if flag else kept).append(r)
        c = Counter(r["outcome"] for r in skipped)
        lines.append(f"{label} · замеров {len(usable)}/{len(rows)}")
        if key == "ml" and model:
            m = json.loads(model[0])
            lines.append(
                f"Обучение · {m['n']} циклов, проигрышей {m['losses']}"
                + ("" if "weights" in m else " · сбор данных")
            )
        if not usable:
            continue
        if len(usable) != len(rows):
            lines.append("Сравнение на тех же входах · " + describe(usable))
        lines.append("Остались бы · " + describe(kept))
        lines.append(
            f"Пропустили бы ✅{c['WIN']} ❌{c['LOSS']} ➖{c['DRAW']} ⏳{c['PENDING']} ❔{c['UNKNOWN']}"
        )
    lines.append(
        "Каждый тест отдельно. Суммы условные, по завершённым циклам при 92% и 100 × 2,5 после проигрыша. Ничьи и пропуски вне WR. Модель учится на прошлых днях."
    )
    return "\n".join(lines)
