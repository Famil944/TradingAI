"""Prospective analysis of published forecasts. No trading or publication gates."""

import json
import logging
import math
import sqlite3
import time
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

from services.otc_consensus_refinement import money
from services.otc_dmi_shadow import dmi_features
from services.otc_live_policy import live_version
from services.otc_risk_lab import TickBuffer, assess, daily_model
from services.otc_strategy import aggregate

MSK = ZoneInfo("Europe/Moscow")
MODELS = {"S2": "bb_reentry", "S5": "exhaustion", "Трио": "triple_agreement"}
TESTS = {
    "trend": "Антитренд M5",
    "bounce": "Сильный отскок",
    "hours": "Без 00, 08 и 19 МСК",
}
FILE = "published-lab-v1.db"


def local(timestamp):
    return datetime.fromtimestamp(timestamp, MSK)


def countertrend_risk(closed, cutoff, direction):
    """Frozen hypothesis v1. Missing bars never count as a pass."""
    bars = closed[-31:]
    if len(bars) != 31 or direction not in ("UP", "DOWN"):
        return None
    for i, b in enumerate(bars):
        if b.time != cutoff - (31 - i) * 60:
            return None
        if not all(math.isfinite(x) for x in (b.open, b.high, b.low, b.close)):
            return None
        if not 0 < b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high:
            return None
    tr = [max(b.high, a.close) - min(b.low, a.close) for a, b in zip(bars, bars[1:])]
    typical = median(tr[-21:-1])
    if typical <= 0:
        return None
    sign = 1 if direction == "UP" else -1
    moves = [sign * (bars[-1].close - bars[-1 - n].close) for n in (5, 15, 30)]
    return dict(
        flagged=all(m < 0 for m in moves) and tr[-1] <= typical,
        moves=moves,
        last_range=tr[-1],
        median_range=typical,
    )


def features(minutes, entry, direction):
    cutoff = entry - 60
    bars = [b for b in minutes if b.time + 60 <= cutoff][-760:]
    end = cutoff // 300 * 300
    dmi = dmi_features(aggregate(bars, 300), end, bar_seconds=300)
    up = direction == "UP"
    result = dict(
        asof=cutoff,
        dmi=dmi,
        trend=None,
        bounce=None,
        hours=local(entry).hour not in (0, 8, 19),
        countertrend_v1=countertrend_risk(bars, cutoff, direction),
    )
    if dmi:
        against = dmi["minus"] > dmi["plus"] if up else dmi["plus"] > dmi["minus"]
        result["trend"] = not (dmi["adx"] > 25 and against)
    if not bars or bars[-1].time + 60 != cutoff:
        return result
    b = bars[-1]
    if not all(math.isfinite(x) for x in (b.open, b.high, b.low, b.close)) or not (
        0 < b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high
        and b.high > b.low
    ):
        return result
    span = b.high - b.low
    wick = (
        min(b.open, b.close) - b.low if up else b.high - max(b.open, b.close)
    ) / span
    position = (b.close - b.low if up else b.high - b.close) / span
    body = (b.close - b.open) * (1 if up else -1) / span
    result.update(
        wick=wick,
        position=position,
        body=body,
        span=span,
        bounce=body > 0 and wick >= 0.35 and position >= 0.7,
    )
    if len(bars) >= 15 and all(
        y.time - x.time == 60 for x, y in zip(bars[-15:], bars[-14:])
    ):
        result["volatility_pct"] = (
            100
            * sum(
                max(y.high - y.low, abs(y.high - x.close), abs(y.low - x.close))
                for x, y in zip(bars[-15:], bars[-14:])
            )
            / 14
            / b.close
        )
    return result


class Lab:
    def __init__(self, root, started):
        self.ticks = TickBuffer()
        self.path = Path(root) / "data" / FILE
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS epoch(id INTEGER PRIMARY KEY,started REAL)"
            )
            db.execute("INSERT OR IGNORE INTO epoch VALUES(1,?)", (started,))
            db.execute("INSERT OR IGNORE INTO epoch VALUES(2,?)", (started,))
            db.execute("INSERT OR IGNORE INTO epoch VALUES(3,?)", (started,))
            db.execute(
                "CREATE TABLE IF NOT EXISTS risk_models(day INTEGER,version TEXT,payload TEXT,PRIMARY KEY(day,version))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS observations(signal_id TEXT PRIMARY KEY,payload TEXT NOT NULL)"
            )
        try:
            daily_model(self.path, started)
        except Exception:
            logging.getLogger(__name__).exception("Risk training deferred")

    def record(
        self, ident, entry, direction, minutes, observed, quote, selected, ticks=()
    ):
        if not entry - 60 <= observed < entry:
            return
        data = features(minutes, entry, direction)
        data.update(
            observed=observed,
            quote_age=observed - quote if quote is not None else None,
            tenure=observed - selected if selected is not None else None,
        )
        try:
            data["risk"] = assess(
                data, entry, direction, minutes, ticks, daily_model(self.path, observed)
            )
        except Exception:
            logging.getLogger(__name__).exception("Risk experiment unavailable")
        with closing(sqlite3.connect(self.path, timeout=0.5)) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO observations VALUES(?,?)",
                (ident, json.dumps(data, allow_nan=False)),
            )


def read(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)


def health(root, now):
    try:
        h = json.loads((root / "logs/runtime-health.json").read_text(encoding="utf-8"))
        age = h.get("quote_age")
        lag = now - h["at"]
        if not 0 <= lag <= 35:
            status = "Статус устарел"
        elif (
            h.get("running")
            and age is not None
            and 0 <= age <= 8
            and h.get("catalogue_age") is not None
            and 0 <= h["catalogue_age"] <= 60
        ):
            status = f"🟢 Котировка {age:.1f} с на {local(h['at']):%H:%M:%S}"
        else:
            status = "🔴 Нет свежих данных · " + str(h.get("phase", "—"))
    except (OSError, ValueError, TypeError, KeyError):
        status = "Нет статуса"
    try:
        slot = int(now) // 15
        with closing(read(root / "data/hourly-coverage.db")) as db:
            n, fresh = db.execute(
                "SELECT COUNT(*),coalesce(sum(fresh),0) FROM samples WHERE slot>=? AND slot<?",
                (slot - 240, slot),
            ).fetchone()
        return (
            status
            + f"\nЗа час из 240 замеров свежих {fresh}, несвежих {n - fresh}, нет записи {240 - n}"
        )
    except sqlite3.Error:
        return status + "\nНет истории связи"


def stats(rows):
    outcomes = Counter(r["outcome"] for r in rows)
    first = Counter(r["attempts"][0] for r in rows if r["attempts"])
    stages = Counter(len(r["attempts"]) for r in rows if r["outcome"] == "WIN")
    known = outcomes["WIN"] + outcomes["LOSS"]
    days = len(
        {local(r["entry_at"]).date() for r in rows if r["outcome"] in ("WIN", "LOSS")}
    )
    net = partial = equity = peak = drawdown = 0
    events = Counter()
    for r in rows:
        states = r["attempts"]
        amount = money(states, 92, 4)[0]
        if r["outcome"] not in ("WIN", "LOSS", "DRAW"):
            partial += amount
            continue
        net += amount
        for i in range(len(states)):
            events[r["entry_at"] + 60 * (i + 1)] += (
                money(states[: i + 1], 92, 4)[0] - money(states[:i], 92, 4)[0]
            )
    for t in sorted(events):
        equity += events[t]
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)

    def rate(c):
        n = c["WIN"] + c["LOSS"]
        return f"{100 * c['WIN'] / n:.1f}%" if n else "—"

    return (
        (
            f"Цикл {rate(outcomes)} · ✅{outcomes['WIN']} ❌{outcomes['LOSS']} · {days} дн.\n"
            f"Первый {rate(first)} · победы ①–④ "
            + " / ".join(str(stages[i]) for i in range(1, 5))
            + f"\nНичьи {outcomes['DRAW']} · ❔{outcomes['UNKNOWN']} · ⏳{outcomes['PENDING']}\n"
            f"Итог {net:+.2f} ₽ · просадка {drawdown:.2f} ₽"
            + (f" · часть открытых/❔ {partial:+.2f} ₽" if partial else "")
        ),
        known,
        days,
    )


def diagnostics(rows):
    lines = ["Сравнение групп · медианы"]
    for state in ("LOSS", "WIN"):
        group = [r for r in rows if r["outcome"] == state]
        if not group:
            lines.append(f"{state} · пока нет")
            continue

        def mid(key):
            values = [r["lab"][key] for r in group if r["lab"].get(key) is not None]
            return f"{median(values):.2f}" if values else "—"

        lines.append(
            f"{state} · {len(group)} · совпали модели {sum(r['shared'] for r in group)}\n"
            f"ADX {mid('adx')} · волатильность {mid('volatility_pct')}% · тень {mid('wick_pct')}%\n"
            f"Возраст цены {mid('quote_age')} с · в потоке {mid('tenure_min')} мин"
        )
    lines.append("Последние полные проигрыши")
    losses = sorted(
        (r for r in rows if r["outcome"] == "LOSS"),
        key=lambda r: r["entry_at"],
        reverse=True,
    )
    for r in losses[:5]:
        lab = r["lab"]
        flags = " / ".join(name for k, name in TESTS.items() if lab.get(k) is False)
        lines.append(
            f"{local(r['entry_at']):%d.%m %H:%M} {r['raw_symbol']} {r['direction']} · отсев {flags or '—'}"
        )
    return "\n".join(lines) if losses else "\n".join(lines[:-1])


def protection_report(rows, started):
    fresh = [r for r in rows if r["sent_at"] >= started]
    measured = [
        r
        for r in fresh
        if r["lab"].get("countertrend_v1") is not None
        and r["lab"]["observed"] >= started
    ]
    kept = [r for r in measured if not r["lab"]["countertrend_v1"]["flagged"]]
    skipped = [r for r in measured if r["lab"]["countertrend_v1"]["flagged"]]

    def line(label, group):
        c = Counter(r["outcome"] for r in group)
        n = c["WIN"] + c["LOSS"]
        wr = f"{100 * c['WIN'] / n:.1f}%" if n else "—"
        first = Counter(r["attempts"][0] for r in group if r["attempts"])
        return (
            f"{label} · {wr} ✅{c['WIN']} ❌{c['LOSS']} ➖{c['DRAW']} "
            f"⏳{c['PENDING']} ❔{c['UNKNOWN']} · первый {first['WIN']}/{first['LOSS']}"
        )

    return "\n".join(
        [
            f"🛡 Трио · против движения 5/15/30 мин · с {local(started):%d.%m %H:%M} МСК",
            "Отсев при диапазоне свечи не выше медианы 20 предыдущих. Только тест.",
            line("Контроль", measured),
            line("Остались бы", kept),
            line("Пропустили бы", skipped),
            f"Без замера {len(fresh) - len(measured)} · первый вход в формате победы/поражения",
        ]
    )


def report(root, model="S2", now=None):
    from services.otc_strategies_live import load_live_signals

    root = Path(root)
    now = time.time() if now is None else now
    status = health(root, now)
    try:
        with closing(read(root / "data" / FILE)) as db:
            started = db.execute("SELECT started FROM epoch WHERE id=1").fetchone()[0]
            protection = db.execute("SELECT started FROM epoch WHERE id=2").fetchone()
            evidence = {
                i: json.loads(p)
                for i, p in db.execute("SELECT signal_id,payload FROM observations")
            }
        live = [
            r
            for r in load_live_signals(root / "data/community-live.db", started)
            if r["strategy"] in MODELS.values()
            and r["version"] == live_version(r["strategy"])
            and r["seconds"] == 60
            and r["expires_at"] - r["entry_at"] == 240
            and r["sent_at"] <= now
        ]
    except (sqlite3.Error, ValueError, TypeError):
        return status + "\nЖурнал лаборатории временно недоступен."

    def key(r):
        return r["raw_symbol"], r["entry_at"], r["direction"]

    counts = Counter(map(key, live))
    rows = [r for r in live if r["strategy"] == MODELS[model]]
    for r in rows:
        lab = evidence.get(r["id"], {})
        if (
            lab.get("asof") != r["entry_at"] - 60
            or lab.get("observed", now) > r["sent_at"]
        ):
            lab = {}
        r["shared"] = counts[key(r)] > 1
        if lab:
            lab["adx"] = (lab.get("dmi") or {}).get("adx")
            if lab.get("wick") is not None:
                lab["wick_pct"] = lab["wick"] * 100
            if lab.get("tenure") is not None:
                lab["tenure_min"] = lab["tenure"] / 60
        if model != "S2":
            lab.pop("hours", None)
        r["lab"] = lab
    lines = [
        f"🧪 Лаборатория · {model} · M1 ×4\nС {local(started):%d.%m %H:%M} МСК · только фон",
        status,
        f"Все модели · {len(counts)} уникальных входов\n{model} · отправлено {len(rows)}, без замера {sum(not r['lab'] for r in rows)}",
        "Контроль · все сигналы модели\n" + stats(rows)[0],
    ]
    if model == "Трио" and protection:
        lines.append(protection_report(rows, protection[0]))
    for k, title in TESTS.items():
        if k == "hours" and model != "S2":
            continue
        usable = [r for r in rows if isinstance(r["lab"].get(k), bool)]
        kept = [r for r in usable if r["lab"][k]]
        rejected = Counter(r["outcome"] for r in usable if not r["lab"][k])
        detail, n, days = stats(kept)
        lines.append(
            f"{title} · прошло {len(kept)}/{len(usable)} · нет данных {len(rows) - len(usable)}"
        )
        if len(usable) != len(rows) and usable:
            lines.append("Контроль с данными\n" + stats(usable)[0])
        lines.append(
            detail
            + f"\nОтсеяно ❌{rejected['LOSS']} и ✅{rejected['WIN']}\n"
            + (
                "Можно оценивать"
                if n >= 200 and days >= 7 and now - started >= 7 * 86400
                else f"Сбор · {n}/200 исходов · {days}/7 дней"
            )
        )
    lines.extend(
        [
            diagnostics(rows),
            "Модель 100 → 250 → 625 → 1562,50 ₽ · 92%. Итог и просадка по завершённым циклам, включая ничьи. Совпадения не суммировать.",
        ]
    )
    return "\n\n".join(lines)
