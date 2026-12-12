"""Selected live portfolio and an isolated prospective S5 control."""

from services.otc_market import symbol_priority
from services.otc_quality_shadow import QualityShadow


def triple_candidates(snapshot, now):
    from services.otc_community_cycles import VERSION
    from services.otc_consensus_shadow import candidates
    from services.otc_live_policy import LIVE_VERSION

    selected = {}
    for r in candidates(snapshot, now):
        if set(r.get("supporters", ())) != {"S1", "S2", "S5"} or r.get("opponents"):
            continue
        row = dict(
            r,
            expires_at=r["entry_at"] + 240,
            version=LIVE_VERSION,
            experiment=dict(
                version=VERSION,
                method="triple_agreement",
                cycle_seconds=60,
                attempts=4,
                same_direction=True,
            ),
        )
        selected.setdefault((row["symbol"], row["entry_at"], row["direction"]), row)
    return list(selected.values())


class S5Control(QualityShadow):
    filename = "selected-s5-control.db"
    label = "S5 control after portfolio selection"

    def candidate_rows(self, snapshot, now):
        from services.otc_community_cycles import prepare

        rows = [
            r
            for r in prepare(snapshot, now, attempts=4, include_triple=False)
            if r["experiment"]["method"] == "exhaustion"
        ]
        if not rows:
            return []
        r = min(
            rows,
            key=lambda x: (symbol_priority(x["symbol"]), -x["payout"], x["symbol"]),
        )
        return [
            dict(
                r,
                version="selected-s5-control-v1",
                cycle_seconds=60,
                arms={"base": True},
                experiment=dict(r["experiment"], strategy="S5", shadow_only=True),
            )
        ]


def control_report(root):
    import time
    from collections import Counter
    from pathlib import Path

    from services.otc_quality_recovery import load_evidence
    from services.otc_strategies_live import evaluate_cycle

    now = time.time()
    rows, prices, _ = load_evidence(root, now, S5Control.filename)
    totals, first, stages = Counter(), Counter(), Counter()
    net = 0
    for r in rows:
        states, _, result = evaluate_cycle(
            dict(r, seconds=60),
            prices,
            now,
            Path(root) / "data/market-history.db",
            max_attempts=4,
        )
        totals[result] += 1
        if states:
            first[states[0]] += 1
        if result == "WIN":
            stages[len(states)] += 1
        if result in ("WIN", "LOSS", "DRAW"):
            net += sum(
                100 * 2.5**i * (0.92 if s == "WIN" else -1 if s == "LOSS" else 0)
                for i, s in enumerate(states)
            )

    def rate(c):
        n = c["WIN"] + c["LOSS"]
        return f"{100 * c['WIN'] / n:.1f}%" if n else "—"

    return (
        "🧪 S5 · контроль в фоне\nТолько новые сигналы после смены состава.\n"
        "M1 · 4 попытки всего · без рассылки пользователям\n\n"
        f"Цикл: {rate(totals)} · ✅ {totals['WIN']} / ❌ {totals['LOSS']}\n"
        f"Первый вход: {rate(first)} · ✅ {first['WIN']} / ❌ {first['LOSS']}\n"
        + "Победы по попыткам: "
        + " / ".join(f"{i}: {stages[i]}" for i in range(1, 5))
        + "\n"
        f"⏳ {totals['PENDING']} · ➖ {totals['DRAW']} · ❔ {totals['UNKNOWN']}\n"
        f"Модель завершённых циклов: {net:+.2f} ₽\n"
        "Ставки 100 → 250 → 625 → 1562,50; выплата 92%. Не результат счёта."
    )
