"""Frozen RSI divergence on actually published S2; never changes delivery."""

import asyncio
import json
import math
import sqlite3
import time
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from services.otc_early_lead import EarlyJournal
from services.otc_quality_shadow import QualityShadow
from services.otc_strategy import atr

VERSION = "s2-rsi14-pivot2-divergence-v1"


def rsi_series(values, period=14):
    result = [None] * len(values)
    gain = loss = 0.0
    for i in range(1, len(values)):
        delta = values[i] - values[i - 1]
        up, down = max(delta, 0), max(-delta, 0)
        if i <= period:
            gain += up / period
            loss += down / period
        else:
            gain = (gain * (period - 1) + up) / period
            loss = (loss * (period - 1) + down) / period
        if i >= period:
            result[i] = (
                100 - 100 / (1 + gain / loss) if loss else 100.0 if gain else 50.0
            )
    return result


def feature(minutes, asof, direction):
    evidence = dict(
        version=VERSION, asof=asof, passed=False, reason="insufficient_history"
    )
    bars = [b for b in minutes if b.time + 60 <= asof][-250:]
    if len(bars) < 60 or bars[-1].time + 60 != asof:
        return evidence
    if (
        direction not in ("UP", "DOWN")
        or any(b.time - a.time != 60 for a, b in zip(bars, bars[1:]))
        or any(
            not all(
                math.isfinite(v) and v > 0 for v in (b.open, b.high, b.low, b.close)
            )
            or not b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high
            for b in bars
        )
    ):
        return dict(evidence, reason="invalid_history")
    values = rsi_series([b.close for b in bars])
    price = [b.low if direction == "UP" else b.high for b in bars]
    pivots = [
        i
        for i in range(14, len(bars) - 2)
        if all(
            price[i] < price[j] if direction == "UP" else price[i] > price[j]
            for j in (i - 2, i - 1, i + 1, i + 2)
        )
    ]
    if len(pivots) < 2:
        return dict(evidence, reason="no_two_confirmed_pivots")
    a, b = pivots[-2:]
    confirmed_at = bars[b + 2].time + 60
    evidence.update(
        pivots=[bars[a].time, bars[b].time],
        confirmed_at=confirmed_at,
        prices=[price[a], price[b]],
        rsi=[values[a], values[b]],
    )
    if not 3 <= b - a <= 30 or asof - confirmed_at > 300:
        return dict(evidence, reason="pivots_too_far_or_old")
    scale = atr(bars[: b + 1], 14)
    sign = 1 if direction == "UP" else -1
    price_change = sign * (price[a] - price[b])
    rsi_change = sign * (values[b] - values[a])
    passed = bool(
        scale and scale > 0 and price_change >= 0.1 * scale and rsi_change >= 3
    )
    return dict(
        evidence,
        atr=scale,
        price_change=price_change,
        rsi_change=rsi_change,
        passed=passed,
        reason="confirmed" if passed else "no_divergence",
    )


class PublishedJournal(EarlyJournal):
    def record(self, rows):
        # Live publication already owns the slots, including early WIN release.
        # Never apply a second shadow cooldown or replace the published pair.
        with closing(sqlite3.connect(self.path, timeout=3)) as db:
            db.execute("BEGIN IMMEDIATE")
            for r in rows:
                db.execute(
                    "INSERT OR IGNORE INTO candidates VALUES(?,?,?,?,?,?)",
                    (
                        r["version"],
                        r["symbol"],
                        r["entry_at"],
                        r["expires_at"],
                        r["observed_at"],
                        json.dumps(r, allow_nan=False),
                    ),
                )
            db.commit()


class S2DivergenceShadow(QualityShadow):
    method = "bb_reentry"
    code = "S2"
    record_version = VERSION
    filename = "s2-divergence-shadow.db"
    label = "S2 RSI divergence paired control"

    def __init__(self, root, clock=time.time):
        super().__init__(root, clock)
        self.journal = PublishedJournal(self.journal.path)
        self.queue = []
        with closing(sqlite3.connect(self.journal.path)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS study_epoch(id INTEGER PRIMARY KEY,started REAL)"
            )
            db.execute("INSERT OR IGNORE INTO study_epoch VALUES(1,?)", (clock(),))
            self.started_at = db.execute(
                "SELECT started FROM study_epoch WHERE id=1"
            ).fetchone()[0]
            db.commit()

    def observe_published(self, candidate, ident, sent_at):
        exp = candidate["experiment"]
        evidence = candidate.get("divergence") or {}
        if (
            exp.get("method") != self.method
            or exp.get("cycle_seconds") != 60
            or candidate["expires_at"] - candidate["entry_at"] != 240
            or evidence.get("version") != VERSION
            or evidence.get("asof") != candidate["entry_at"] - 60
            or not self.started_at <= sent_at < candidate["entry_at"]
            or self.clock() >= candidate["entry_at"]
        ):
            return
        row = dict(
            candidate,
            version=self.record_version,
            cycle_seconds=60,
            observed_at=sent_at,
            source_signal_id=ident,
            arms=dict(base=True, divergence=bool(evidence.get("passed"))),
            experiment=dict(exp, strategy=self.code, shadow_only=True, attempts=4),
        )
        self.sampler.register([row], self.clock())
        self.queue.append(row)

    async def flush(self):
        if self.queue:
            batch = list(self.queue)
            await asyncio.to_thread(self.journal.record, batch)
            del self.queue[: len(batch)]
        await super().flush()

    async def tick(self, session, cycles):
        await self.flush()


class S5DivergenceShadow(S2DivergenceShadow):
    method = "exhaustion"
    code = "S5"
    record_version = "s5-rsi14-pivot2-divergence-v1"
    filename = "s5-divergence-shadow.db"
    label = "S5 RSI divergence paired control"


def report(root, now=None, *, observer_type=S2DivergenceShadow):
    from services.otc_quality_recovery import load_evidence
    from services.otc_strategies_live import evaluate_cycle, load_live_signals

    root = Path(root)
    now = time.time() if now is None else now
    code = observer_type.code
    path = root / "data" / observer_type.filename
    if not path.exists():
        return f"🧪 {code} · дивергенция RSI\nТест ещё не запущен."
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        started = db.execute("SELECT started FROM study_epoch WHERE id=1").fetchone()[0]
    rows, prices, _ = load_evidence(root, now, observer_type.filename)
    rows = [r for r in rows if r["version"] == observer_type.record_version]
    captured = {r["source_signal_id"] for r in rows}
    published = [
        r
        for r in load_live_signals(root / "data/community-live.db", started)
        if r["strategy"] == observer_type.method
        and r["seconds"] == 60
        and r["expires_at"] - r["entry_at"] == 240
        and r["sent_at"] <= now
    ]
    missing = sum(r["id"] not in captured for r in published)
    stamp = datetime.fromtimestamp(started, ZoneInfo("Europe/Moscow")).strftime(
        "%d.%m %H:%M МСК"
    )
    lines = [
        f"🧪 {code} · дивергенция RSI",
        f"С {stamp} · M1 · 4 попытки всего",
        f"Отправлено {code}: {len(published)} · в тесте: {len(rows)} · пропуски: {missing}",
        "Контроль и фильтр используют одни и те же входы и цены.",
    ]
    evaluated = [
        (
            r,
            *evaluate_cycle(
                dict(r, seconds=60),
                prices,
                now,
                root / "data/market-history.db",
                max_attempts=4,
            )[::2],
        )
        for r in rows
    ]
    for arm, title in [
        ("base", f"Все {code} · контроль"),
        ("divergence", f"{code} с дивергенцией"),
    ]:
        totals, first, stages = Counter(), Counter(), Counter()
        net = partial = 0
        for r, states, result in evaluated:
            if not r["arms"][arm]:
                continue
            totals[result] += 1
            if states:
                first[states[0]] += 1
            if result == "WIN":
                stages[len(states)] += 1
            amount = sum(
                100 * 2.5**i * (0.92 if s == "WIN" else -1 if s == "LOSS" else 0)
                for i, s in enumerate(states)
            )
            if result in ("WIN", "LOSS", "DRAW"):
                net += amount
            else:
                partial += amount

        def rate(c):
            n = c["WIN"] + c["LOSS"]
            return f"{100 * c['WIN'] / n:.1f}%" if n else "—"

        lines += [
            "",
            f"{title} · {sum(totals.values())} входов",
            f"Цикл: {rate(totals)} · ✅ {totals['WIN']} / ❌ {totals['LOSS']}",
            f"Первый: {rate(first)} · ✅ {first['WIN']} / ❌ {first['LOSS']}",
            "Победы по попыткам: "
            + " / ".join(f"{i}: {stages[i]}" for i in range(1, 5)),
            f"⏳ {totals['PENDING']} · ➖ {totals['DRAW']} · ❔ {totals['UNKNOWN']}",
            f"Модель завершённых: {net:+.2f} ₽; известная часть незавершённых: {partial:+.2f} ₽",
        ]
    lines += [
        "",
        "RSI(14), экстремумы 2+2 свечи; только подтверждённые до сигнала.",
        "100 → 250 → 625 → 1562,50; выплата 92%. Не результат счёта.",
        "Ничьи, ожидание и ❔ исключены из WR. Основа не меняется.",
    ]
    return "\n".join(lines)
