"""Frozen 20-bar range rejection hypothesis; prospective, shadow-only.

Channel definition: https://chartschool.stockcharts.com/table-of-contents/
technical-indicators-and-overlays/technical-overlays/price-channels
Reversal rules are our hypothesis, not a validated vendor strategy.
"""
import math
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

VERSION = "false-break-range20-m1-four-v1"


def decision(minutes, cutoff):
    bars = [b for b in minutes if b.time + 60 <= cutoff][-21:]
    if len(bars) != 21 or bars[-1].time + 60 != cutoff:
        return None
    if any(b.time - a.time != 60 for a, b in zip(bars, bars[1:])):
        return None
    if any(not all(math.isfinite(v) and v > 0 for v in (b.open, b.high, b.low, b.close))
           or not b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high for b in bars):
        return None
    previous, last = bars[:-1], bars[-1]
    upper, lower = max(b.high for b in previous), min(b.low for b in previous)
    if not lower < last.close < upper or upper <= lower:
        return None
    up_break, down_break = last.high > upper, last.low < lower
    # Reject ambiguous candles that swept BOTH boundaries. A touch is not a break.
    if up_break == down_break:
        return None
    return dict(direction="DOWN" if up_break else "UP", upper=upper, lower=lower,
                lookback=20, channel_end=previous[-1].time + 60,
                signal_end=last.time + 60, signal_high=last.high,
                signal_low=last.low, signal_close=last.close, version=VERSION)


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
                         experiment=dict(strategy="FB", version=VERSION,
                                         cycle_seconds=60, attempts=4, shadow_only=True)))
    # Same established instrument priority; never select using future outcomes.
    return [min(rows, key=lambda r: (symbol_priority(r["symbol"]), -r["payout"], r["symbol"]))] if rows else []


class FalseBreakShadow(QualityShadow):
    filename = "false-break-shadow.db"
    label = "False break range20 M1 four attempts v1"

    def candidate_rows(self, snapshot, now):
        return candidates(snapshot, now)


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
    rows, prices, _ = load_evidence(root, now, FalseBreakShadow.filename)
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
        "🧪 Ложный пробой · диапазон 20 M1", f"С начала теста: {since}",
        f"Входов: {len(rows)} · только фон · 4 попытки всего",
        f"WR цикла: {rate(counts)} · ✅{counts['WIN']} ❌{counts['LOSS']}",
        f"Первый вход: {rate(first)} · ✅{first['WIN']} ❌{first['LOSS']}",
        "Победы по попыткам: " + " / ".join(f"{i}: {stages[i]}" for i in range(1, 5)),
        f"Ничья {counts['DRAW']} · ждут {counts['PENDING']} · ? {counts['UNKNOWN']}",
        f"Модель завершённых циклов: {completed:+.2f} ₽",
        f"Известные потери в незавершённых/неизвестных: {partial:+.2f} ₽",
        "100→250→625→1562,50; фиксированная выплата 92%. Не прибыль на счёте.",
        "Пробой одной границы предыдущих 20 свечей и закрытие строго внутри. Обе границы пробиты — пропуск.",
        "Сигнал за 15–20 с до следующей минуты; последняя закрытая свеча известна заранее.",
        "Повтор только после LOSS; WIN, ничья или ? останавливают цикл.",
        "Новый тест, короткая выборка до 12 декабря. Автопереноса в основу нет."])
