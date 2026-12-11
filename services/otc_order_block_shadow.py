"""Frozen candle-zone hypothesis: impulse/BOS, first confirmed retest.
No actual order-book or institutional-flow evidence is inferred.
"""
import math
import sqlite3
from contextlib import closing
from statistics import median
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from services.otc_delivery_guard import check_data
from services.otc_market import symbol_priority
from services.otc_quality_shadow import QualityShadow
from services.otc_quality_recovery import load_evidence
from services.otc_strategies_live import evaluate_cycle

VERSION = "order-block-first-retest-m1-four-v1"


def decision(minutes, cutoff):
    # A zone becomes knowable only AFTER the impulse closes. Never backdate it.
    bars = [b for b in minutes if b.time + 60 <= cutoff][-80:]
    if len(bars) < 60 or bars[-1].time + 60 != cutoff:
        return None
    if any(b.time-a.time != 60 for a,b in zip(bars,bars[1:])):
        return None
    if any(not all(math.isfinite(v) and v > 0 for v in (b.open,b.high,b.low,b.close))
           or not b.low <= min(b.open,b.close) <= max(b.open,b.close) <= b.high for b in bars):
        return None
    found = []
    last = bars[-1]
    # Retest must occur 1..20 closed minutes after confirmation.
    for i in range(max(21,len(bars)-21), len(bars)-1):
        impulse = bars[i]
        prior = bars[i-20:i]
        scale = median(max(b.high-b.low,abs(b.high-a.close),abs(b.low-a.close))
                       for a,b in zip(bars[i-21:i-1],prior))
        span = impulse.high-impulse.low
        if scale <= 0 or span <= 0 or abs(impulse.close-impulse.open) < 1.5*scale:
            continue
        if abs(impulse.close-impulse.open)/span < .7:
            continue
        up = impulse.close > impulse.open
        level = max(b.high for b in prior) if up else min(b.low for b in prior)
        if not (impulse.close > level if up else impulse.close < level):
            continue
        opposite = next((j for j in range(i-1,max(-1,i-6),-1)
                         if (bars[j].close < bars[j].open if up else bars[j].close > bars[j].open)), None)
        if opposite is None:
            continue
        zone = bars[opposite]
        if not zone.low < zone.high:
            continue
        if any(b.low <= zone.high and b.high >= zone.low for b in bars[i+1:-1]):
            continue  # First touch only, even when an earlier touch did not bounce.
        if any((b.close < zone.low if up else b.close > zone.high) for b in bars[i+1:-1]):
            continue
        touched = last.low <= zone.high and last.high >= zone.low
        bounced = (last.close > zone.high and last.close > last.open if up
                   else last.close < zone.low and last.close < last.open)
        if touched and bounced:
            found.append(dict(direction='UP' if up else 'DOWN', lower=zone.low, upper=zone.high,
                              zone_at=zone.time, confirmed_at=impulse.time+60,
                              retest_at=last.time+60, broken_level=level, baseline_range=scale,
                              rule_version=VERSION))
    if not found or len({r['direction'] for r in found}) != 1:
        return None
    return max(found,key=lambda r:r['confirmed_at'])


def candidates(snapshot, now):
    entry = int(now) // 60 * 60 + 60
    if snapshot is None or not 15 <= entry - now <= 20:
        return []
    history, assets, _, _ = snapshot
    rows = []
    for symbol, minutes in history.items():
        row = dict(symbol=symbol, entry_at=entry, expires_at=entry + 240,
                   cycle_seconds=60, feature_asof=entry - 60, observed_at=now,
                   gates={"cycle": True})
        if check_data(row, snapshot, now) is not None:
            continue
        evidence = decision(minutes, entry - 60)
        if evidence is None:
            continue
        asset = assets[symbol]
        rows.append(dict(row, name=asset.name or symbol, payout=asset.payout,
                         direction=evidence["direction"], evidence=evidence,
                         version=VERSION, arms={"base": True},
                         experiment=dict(strategy="OB", version=VERSION,
                                         cycle_seconds=60, attempts=4, shadow_only=True)))
    # Same established instrument priority; never select using future outcomes.
    return [min(rows, key=lambda r: (symbol_priority(r["symbol"]), -r["payout"], r["symbol"]))] if rows else []


class OrderBlockShadow(QualityShadow):
    filename = "order-block-shadow.db"
    label = "Order block first retest M1 four attempts v1"

    def __init__(self, root, clock=time.time, *, collect=True):
        self.collect = collect
        super().__init__(root, clock=clock)
        with closing(sqlite3.connect(self.journal.path)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS experiment_window(id INTEGER PRIMARY KEY,started REAL,ends REAL)')
            started = clock()
            db.execute('INSERT OR IGNORE INTO experiment_window VALUES(1,?,?)',(started,started+86400))
            self.started_at, self.ends_at = db.execute('SELECT started,ends FROM experiment_window WHERE id=1').fetchone()
            db.commit()

    def candidate_rows(self, snapshot, now):
        return candidates(snapshot, now) if self.collect and self.started_at <= now < self.ends_at else []


def model_net(states):
    net = 0
    for i, state in enumerate(states[:4]):
        stake = 100 * 2.5 ** i
        if state == "LOSS":
            net -= stake
        elif state == "WIN":
            net += stake * .92
            break
        else:
            break
    return net


def report(root, strategy="all", now=None, *, segment="all"):
    root = Path(root)
    now = time.time() if now is None else now
    rows, prices, _ = load_evidence(root, now, OrderBlockShadow.filename)
    rows = [r for r in rows if r["version"] == VERSION
            and (segment != "nearhour" or int(r["entry_at"]) % 3600 >= 2700)]
    counts, first, stages = Counter(), Counter(), Counter()
    completed, partial = 0, 0
    for r in rows:
        states, _, result = evaluate_cycle(dict(r, seconds=60), prices, now,
                                           root / "data/market-history.db", max_attempts=4)
        counts[result] += 1
        if states:
            first[states[0]] += 1
        if result == "WIN":
            stages[len(states)] += 1
        if result in ("WIN", "LOSS", "DRAW"):
            completed += model_net(states)
        else:
            partial += model_net(states)
    def rate(c):
        known = c["WIN"] + c["LOSS"]
        return f"{100*c['WIN']/known:.1f}%" if known else "—"
    since = (datetime.fromtimestamp(min(r["observed_at"] for r in rows), ZoneInfo("Europe/Moscow"))
             .strftime("%d.%m %H:%M МСК") if rows else "ожидаем первый сигнал")
    return "\n".join([
        "🧪 Ордер-блок · первый возврат", f"С начала теста: {since}",
        f"Входов: {len(rows)} · только фон · 4 попытки всего",
        f"WR цикла: {rate(counts)} · ✅{counts['WIN']} ❌{counts['LOSS']}",
        f"Первый вход: {rate(first)} · ✅{first['WIN']} ❌{first['LOSS']}",
        "Победы по попыткам: " + " / ".join(f"{i}: {stages[i]}" for i in range(1, 5)),
        f"Ничья {counts['DRAW']} · ждут {counts['PENDING']} · ? {counts['UNKNOWN']}",
        f"Модель завершённых циклов: {completed:+.2f} ₽",
        f"Известные потери в незавершённых/неизвестных: {partial:+.2f} ₽",
        "100→250→625→1562,50; фиксированная выплата 92%. Не прибыль на счёте.",
        "Импульс: тело ≥1,5 медианного TR20 и ≥70% свечи; закрытие за диапазоном 20 M1. Зона — вся последняя противоположная свеча за 5 минут до импульса.",
        "Сигнал за 15–20 с до следующей минуты; последняя закрытая свеча известна заранее.",
        "Повтор только после LOSS; WIN, ничья или ? останавливают цикл.",
        "Первый возврат за 20 минут: касание и закрытие обратно за зоной по прогнозу. Сбор новых входов автоматически прекращается через 24 часа после запуска; начатые циклы досчитываются. Предварительный тест, не подтверждение крупных заявок."])
