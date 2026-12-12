"""Frozen structural invalidation experiment; no live delivery changes.

An adaptation of volatility-aware exit ideas, NOT Chandelier's formula:
https://www.tradingview.com/support/solutions/43000773013-chandelier-exit/
Anchor = signal candle extreme +/- 0.5 * mean TR14, frozen before first entry.
Only a subsequent CLOSED M1 crossing the anchor can cancel a later attempt.
"""

import json
import math
import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

from services.otc_consensus_refinement import money
from services.otc_strategy import atr

VERSION = "closed-structure-exit-v1"


def anchor(closed):
    value = atr(closed, 14)
    if value is None or not math.isfinite(value) or value <= 0:
        return None
    last = closed[-1]
    return dict(
        version=VERSION,
        asof=last.time + 60,
        atr14_mean=value,
        up_level=last.low - 0.5 * value,
        down_level=last.high + 0.5 * value,
    )


def check(row, closed, cutoff):
    fixed = row.get("structure_exit")
    if not fixed or fixed.get("version") != VERSION or not closed:
        return None
    latest = closed[-1]
    if (
        latest.time + 60 != cutoff
        or cutoff < fixed["asof"]
        or fixed["asof"] >= row["entry_at"]
    ):
        return None
    level = fixed["up_level"] if row["direction"] == "UP" else fixed["down_level"]
    broken = latest.close < level if row["direction"] == "UP" else latest.close > level
    return dict(
        version=VERSION, asof=cutoff, close=latest.close, level=level, broken=broken
    )


def simulate(row, states, checks, now, limit=4):
    taken = []
    for i in range(limit):
        if i:
            target = row["entry_at"] + i * 60
            if now < target:
                return taken, "PENDING"
            evidence = checks.get(i + 1)
            if not evidence or evidence.get("version") != VERSION:
                return taken, "MISSING_CHECK"
            if evidence["broken"]:
                return taken, "STOPPED_LOSS"
        if i >= len(states):
            return taken, "PENDING"
        state = states[i]
        if state == "PENDING":
            return taken, "PENDING"
        taken.append(state)
        if state != "LOSS":
            return taken, state
    return taken, "LOSS"


def report(root, strategy="all", now=None, *, segment="all"):
    from services.otc_quality_recovery import load_evidence
    from services.otc_strategies_live import evaluate_cycle

    root = Path(root)
    now = time.time() if now is None else now
    path = root / "data/consensus-shadow.db"
    rows, prices, _ = load_evidence(root, now, path.name)
    unique = {}
    for r in rows:
        if (
            not r["arms"].get("agreement")
            or (r.get("structure_exit") or {}).get("version") != VERSION
        ):
            continue
        if strategy != "all" and r["experiment"]["strategy"] != strategy:
            continue
        if segment == "nearhour" and int(r["entry_at"]) % 3600 < 45 * 60:
            continue
        unique.setdefault((r["symbol"], r["entry_at"], r["direction"]), r)
    checks = {}
    if path.exists():
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as db:
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='repeat_checks'"
            ).fetchone():
                for s, t, d, step, observed, recorded, payload in db.execute(
                    "SELECT * FROM repeat_checks"
                ):
                    c = json.loads(payload)
                    target = t + (step - 1) * 60
                    evidence = c.get("structure_exit")
                    if (
                        evidence
                        and evidence.get("version") == VERSION
                        and observed <= recorded <= now
                        and 15 <= target - recorded <= 20
                        and evidence["asof"] == target - 60
                    ):
                        checks.setdefault((s, t, d), {})[step] = evidence
    records = []
    for key, r in unique.items():
        states, _, result = evaluate_cycle(
            dict(r, seconds=60),
            prices,
            now,
            root / "data/market-history.db",
            max_attempts=4,
        )
        taken, filtered = simulate(r, states, checks.get(key, {}), now)
        records.append(
            dict(row=r, states=states, result=result, taken=taken, filtered=filtered)
        )
    lines = [
        "🧪 Отмена перекрытий · структура",
        "Исходное согласование, M1, до 4 попыток. Только новые уникальные входы.",
        f"Входов: {len(records)}",
    ]
    for label, outcome, attempts in [
        ("Контроль", "result", "states"),
        ("С отменой", "filtered", "taken"),
    ]:
        c = Counter(r[outcome] for r in records)
        losses = c["LOSS"] + c["STOPPED_LOSS"]
        known = c["WIN"] + losses
        wr = f"{100 * c['WIN'] / known:.1f}%" if known else "—"
        net = sum(money(r[attempts], r["row"]["payout"], 4)[0] for r in records)
        lines.extend(
            [
                "",
                label,
                f"WR цикла: {wr} · ✅{c['WIN']} ❌{losses}",
                f"Из них остановлены с убытком: {c['STOPPED_LOSS']}",
                f"➖{c['DRAW']} · ⏳{c['PENDING']} · ❔{c['UNKNOWN']} · нет проверки {c['MISSING_CHECK']}",
                f"Частичный итог известных ставок: {net:+.0f} ₽",
            ]
        )
    paired = [
        r
        for r in records
        if r["result"] in ("WIN", "LOSS", "DRAW")
        and r["filtered"] in ("WIN", "LOSS", "DRAW", "STOPPED_LOSS")
    ]
    old = sum(money(r["states"], r["row"]["payout"], 4)[0] for r in paired)
    new = sum(money(r["taken"], r["row"]["payout"], 4)[0] for r in paired)
    saved = sum(
        r["result"] == "LOSS" and r["filtered"] == "STOPPED_LOSS" for r in paired
    )
    missed = sum(
        r["result"] == "WIN" and r["filtered"] == "STOPPED_LOSS" for r in paired
    )
    lines.extend(
        [
            "",
            f"На {len(paired)} общих завершённых входах: {old:+.0f} → {new:+.0f} ₽; разница {new - old:+.0f} ₽",
            f"Сокращены полные проигрыши: {saved}. Отсечены последующие победы: {missed}.",
            "\nУровень фиксируется до входа: минимум/максимум сигнальной свечи ±0,5 среднего TR14. Пробой только по закрытой M1.",
            "Ставки 100→250→625→1562,50; выплата при сигнале. Ничья/❔ прекращают цикл. Пропущенные проверки исключены из парного сравнения.",
            "Частичные суммы не являются итоговым балансом. Исполнение и доступность средств не моделируются. Основная рассылка не изменена.",
        ]
    )
    return "\n".join(lines)
