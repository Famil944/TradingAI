"""Prospective S5 confirmation, S4 removal and causal pair cooldown controls."""
import time
from collections import Counter
from pathlib import Path

from services.otc_consensus_shadow import ConsensusShadow, candidates
from services.otc_consensus_refinement import money
from services.otc_quality_recovery import load_evidence
from services.otc_strategies_live import evaluate_cycle
from services.otc_validation_report import load

VERSION = "selective-m1-four-v1"
ARMS = {"base": "Контроль S1–S5", "agreement": "Согласование ≥2",
        "s5": "Согласование с S5", "without_s4": "Без самостоятельных S4",
        "cooldown": "Пауза пары 15 мин после LOSS ×4"}


def cooldowns(rows, prices, now):
    """Only already received live ticks; skipped trades never prolong a pause."""
    blocked = {}
    for r in rows:
        if not r["arms"].get("cooldown") or not now - 900 < r["expires_at"] <= now:
            continue
        states, _, result = evaluate_cycle(dict(r, seconds=60), prices, now, max_attempts=4)
        if result == "LOSS" and states == ["LOSS"] * 4:
            blocked[r["symbol"]] = max(blocked.get(r["symbol"], 0), r["expires_at"] + 900)
    return blocked


class SelectiveShadow(ConsensusShadow):
    filename = "selective-shadow.db"
    label = "Selective S5/S4/cooldown prospective v1"

    def candidate_rows(self, snapshot, now):
        prior, prices = load(self.journal.path, now - 1200, now)
        blocked = cooldowns(prior, prices, now)
        result = []
        for r in candidates(snapshot, now, dict(self.latest_prices)):
            strategy = r["experiment"]["strategy"]
            agreement = r["arms"]["agreement"]
            result.append(dict(r, version=VERSION + ":" + strategy,
                expires_at=r["entry_at"] + 240,
                arms=dict(base=True, agreement=agreement,
                          s5=agreement and "S5" in r["supporters"],
                          without_s4=strategy != "S4",
                          cooldown=blocked.get(r["symbol"], 0) <= now),
                cooldown_until=blocked.get(r["symbol"], 0), decision_at=now,
                experiment=dict(r["experiment"], version=VERSION, attempts=4)))
        return result


def report(root, strategy="all", now=None, *, segment="all"):
    root = Path(root)
    now = time.time() if now is None else now
    rows, prices, _ = load_evidence(root, now, SelectiveShadow.filename)
    rows = [r for r in rows if (strategy == "all" or r["experiment"]["strategy"] == strategy)
            and (segment != "nearhour" or int(r["entry_at"]) % 3600 >= 2700)]
    lines = ["🧪 Новый отбор · S5 / S4 / пауза", "Только новые входы с запуска теста. M1 · 4 попытки всего.",
             "Одинаковый контроль; совпавшие пара/минута/направление считаются один раз."]
    cache = {}
    for arm, label in ARMS.items():
        unique = {}
        for r in rows:
            if r["arms"].get(arm):
                unique.setdefault((r["symbol"], r["entry_at"], r["direction"]), r)
        counts, first, net = Counter(), Counter(), 0
        for key, r in unique.items():
            if key not in cache:
                cache[key] = evaluate_cycle(dict(r, seconds=60), prices, now,
                                           root / "data/market-history.db", max_attempts=4)
            states, _, outcome = cache[key]
            counts[outcome] += 1
            if states:
                first[states[0]] += 1
            net += money(states, 92, 4)[0]
        def rate(c):
            n = c["WIN"] + c["LOSS"]
            return f"{100*c['WIN']/n:.1f}%" if n else "—"
        lines += ["", f"{label} · входов {len(unique)}",
                  f"Цикл {rate(counts)} · ✅{counts['WIN']} ❌{counts['LOSS']} · первый {rate(first)}",
                  f"Ничья {counts['DRAW']} · ждут {counts['PENDING']} · ? {counts['UNKNOWN']}",
                  f"Модель известных попыток: {net:+.0f} ₽"]
    lines += ["", "Модель: 100→250→625→1562,50, фиксированная выплата 92%; не прибыль на счёте.",
              "Без S4: удаляется только его самостоятельный вход; совпадения других методов сохраняются.",
              "Пауза — по обеим сторонам пары, только после известного LOSS из 4 попыток принятого фонового цикла. Пропущенные сигналы паузу не продлевают. ? не считается LOSS.",
              "Фон не меняет основную рассылку. Старые результаты не добавляются."]
    return "\n".join(lines)
