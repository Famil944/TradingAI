"""Prospective frozen hypotheses on the existing agreement baseline only."""

import math
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from services.otc_consensus_shadow import (
    ConsensusShadow,
)
from services.otc_consensus_shadow import (
    candidates as consensus_candidates,
)
from services.otc_quality_recovery import load_evidence
from services.otc_strategies_live import evaluate_cycle

VERSION = "agreement-refinement-v1"
FAMILIES = {
    "S1": "bollinger",
    "S2": "bollinger",
    "S3": "breakout",
    "S4": "ema",
    "S5": "exhaustion",
}
ARMS = {
    "base": "Согласны ≥2 · контроль",
    "families": "Разные группы методов",
    "not_extended": "Цена не ушла далеко",
    "combined": "Оба условия",
}
MSK = ZoneInfo("Europe/Moscow")


def refine(row):
    families = {FAMILIES[s] for s in row.get("supporters", []) if s in FAMILIES}
    feature = row.get("entry_lag") or {}
    price, reference, scale = (
        feature.get(k) for k in ("decision_price", "reference_close", "scale")
    )
    values_ok = all(
        isinstance(v, (int, float)) and math.isfinite(v) and v > 0
        for v in (price, reference, scale)
    )
    decision_at, tick_at = feature.get("decision_at"), feature.get("tick_at")
    timely = (
        isinstance(decision_at, (int, float))
        and isinstance(tick_at, (int, float))
        and 0 <= decision_at - tick_at <= 8
        and decision_at < row["entry_at"]
        and feature.get("reference_at", math.inf) <= decision_at
    )
    distance = (
        (1 if row["direction"] == "UP" else -1) * (price - reference) / scale
        if values_ok and timely
        else None
    )
    diverse = len(families) >= 2
    not_extended = distance is not None and distance <= 0.5
    strategy = row["experiment"]["strategy"]
    return dict(
        row,
        version=VERSION + ":" + strategy,
        arms=dict(
            base=True,
            families=diverse,
            not_extended=not_extended,
            combined=diverse and not_extended,
        ),
        refinement=dict(
            version=VERSION,
            families=sorted(families),
            decision_distance=distance,
            max_distance=0.5,
            reasons=dict(
                families=[] if diverse else ["same_family"],
                not_extended=[]
                if not_extended
                else ["missing_live_price" if distance is None else "already_extended"],
            ),
        ),
        experiment=dict(row["experiment"], version=VERSION),
    )


class ConsensusRefinement(ConsensusShadow):
    filename = "consensus-refinement.db"
    label = "Agreement refinement v1"

    def __init__(self, root, *, collect=True, **kwargs):
        super().__init__(root, **kwargs)
        self.collect = collect

    def candidate_rows(self, snapshot, now):
        if not self.collect:
            return []
        # Freeze the original candidate choice BEFORE applying new filters.
        return [
            refine(r)
            for r in consensus_candidates(snapshot, now, dict(self.latest_prices))
            if r["arms"].get("agreement")
        ]


def money(states, payout, limit):
    """Known legs, including losses before DRAW/UNKNOWN. No invented outcomes."""
    net = 0
    unresolved = 0
    for i, state in enumerate(states[:limit]):
        stake = 100 * 2.5**i
        if state == "LOSS":
            net -= stake
        elif state == "WIN":
            net += stake * payout / 100
            break
        elif state == "DRAW":
            break
        else:
            unresolved = stake
            break
    return net, unresolved


def report(root, strategy="all", now=None, *, segment="all", phase="all"):
    root = Path(root)
    now = time.time() if now is None else now
    rows, prices, _ = load_evidence(root, now, ConsensusRefinement.filename)
    rows = [r for r in rows if r.get("version", "").startswith(VERSION + ":")]
    # First partial day plus three complete days for collection, then validation.
    cutoff = None
    if rows:
        first = datetime.fromtimestamp(min(r["entry_at"] for r in rows), MSK)
        cutoff = (
            first.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=4)
        ).timestamp()
    unique = {}
    for row in rows:
        if strategy != "all" and row["experiment"]["strategy"] != strategy:
            continue
        if segment == "nearhour" and int(row["entry_at"]) % 3600 < 45 * 60:
            continue
        if phase == "collect" and row["entry_at"] >= cutoff:
            continue
        if phase == "validate" and row["entry_at"] < cutoff:
            continue
        unique.setdefault((row["symbol"], row["entry_at"], row["direction"]), row)
    cache = {}
    archive = root / "data" / "market-history.db"
    for key, row in unique.items():
        cache[key] = {}
        for limit in (3, 4, 5):
            states, _, result = evaluate_cycle(
                dict(row, seconds=60), prices, now, archive, max_attempts=limit
            )
            cache[key][limit] = (states, result)
    label = {
        "all": "Весь тест",
        "collect": "Сбор",
        "validate": "Проверка на следующих днях",
    }[phase]
    lines = [
        "🧪 Улучшение согласования · M1",
        label,
        "Архив: сбор остановлен. Последние циклы досчитываются.",
    ]
    if cutoff:
        lines.append(
            "Граница периодов архива: "
            + datetime.fromtimestamp(cutoff, MSK).strftime("%d.%m %H:%M МСК")
        )
    else:
        lines.append("В архиве пока нет сигналов.")
    for arm, title in ARMS.items():
        selected = [(k, r) for k, r in unique.items() if r["arms"].get(arm)]
        first = Counter(cache[k][4][0][0] for k, r in selected if cache[k][4][0])
        n = first["WIN"] + first["LOSS"]
        wr = f"{100 * first['WIN'] / n:.1f}%" if n else "—"
        lines.extend(
            [
                "",
                f"{title}: {len(selected)}/{len(unique)}",
                f"Первый: {wr} · ✅{first['WIN']} ❌{first['LOSS']}",
            ]
        )
        for limit in (3, 4, 5):
            counts = Counter(cache[k][limit][1] for k, r in selected)
            n = counts["WIN"] + counts["LOSS"]
            wr = f"{100 * counts['WIN'] / n:.1f}%" if n else "—"
            net = exposure = 0
            for k, row in selected:
                states, result = cache[k][limit]
                value, unknown = money(states, row["payout"], limit)
                net += value
                exposure += unknown
                if result == "PENDING" and not unknown and len(states) < limit:
                    exposure += 100 * 2 ** len(states)
            lines.append(
                f"×{limit}: {wr} · ✅{counts['WIN']} ❌{counts['LOSS']} ⏳{counts['PENDING']} ➖{counts['DRAW']} ❔{counts['UNKNOWN']}"
            )
            lines.append(
                f"Модель: {net:+.0f} ₽; не рассчитано ставок на {exposure:.0f} ₽"
            )
        # Compare extra attempts only on cycles with known outcomes in both arms.
        for low, high in ((3, 4), (4, 5)):
            paired = [
                (k, r)
                for k, r in selected
                if cache[k][low][1] in ("WIN", "LOSS", "DRAW")
                and cache[k][high][1] in ("WIN", "LOSS", "DRAW")
            ]
            delta = sum(
                money(cache[k][high][0], r["payout"], high)[0]
                - money(cache[k][low][0], r["payout"], low)[0]
                for k, r in paired
            )
            saved = sum(
                cache[k][low][1] == "LOSS" and cache[k][high][1] == "WIN"
                for k, r in paired
            )
            lines.append(
                f"Попытка {high}: спасла {saved}; вклад {delta:+.0f} ₽ на {len(paired)} общих исходах"
            )
    lines.append(
        "\nСтавки 100→250→625→1562,50→3906,25, выплата зафиксирована при сигнале. Учтены известные потери до ничьей/❔. Модель не проверяет доступность баланса и исполнение брокером."
    )
    lines.append(
        "Группы: S1/S2 — Боллинджер; S3, S4, S5 отдельно. Это не доказанная независимость. Порог движения ≤0,5 медианы TR20 фиксирован до результатов."
    )
    return "\n".join(lines)


def collection_report(root, strategy="all", now=None, *, segment="all"):
    return report(root, strategy, now, segment=segment, phase="collect")


def validation_report(root, strategy="all", now=None, *, segment="all"):
    return report(root, strategy, now, segment=segment, phase="validate")
