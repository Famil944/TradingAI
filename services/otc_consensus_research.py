"""Read-only unique-entry combination and entry-lag research, no live filters."""

import math
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

from services.otc_quality_recovery import load_evidence
from services.otc_strategies_live import evaluate_cycle


def entry_price(row, prices, archive):
    value = prices.get((row["symbol"], row["entry_at"]))
    if value is not None:
        return value
    if not archive.exists():
        return None
    with closing(
        sqlite3.connect(archive.resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        found = db.execute(
            "SELECT open FROM bars WHERE symbol=? AND time=? "
            "AND source='otcharts_history' AND revisions=0",
            (row["symbol"], row["entry_at"]),
        ).fetchone()
    return found[0] if found else None


def lag_bucket(row, price):
    feature = row.get("entry_lag") or {}
    scale, reference = feature.get("scale"), feature.get("reference_close")
    if not all(
        isinstance(v, (int, float)) and math.isfinite(v) and v > 0
        for v in (scale, reference, price)
    ):
        return "Нет данных о запаздывании"
    sign = 1 if row["direction"] == "UP" else -1
    distance = sign * (price - reference) / scale
    if distance <= 0:
        return "Цена не ушла по прогнозу"
    if distance <= 0.5:
        return "Ушла до 0,5 диапазона"
    if distance <= 1:
        return "Ушла на 0,5–1 диапазон"
    return "Ушла больше 1 диапазона"


def metric(items, limit):
    cycles = Counter(item[limit][1] for item in items)
    first = Counter(item[limit][0][0] for item in items if item[limit][0])

    def wr(c):
        n = c["WIN"] + c["LOSS"]
        return f"{100 * c['WIN'] / n:.1f}%" if n else "—"

    return (
        f"×{limit}: {wr(cycles)} · ✅{cycles['WIN']} ❌{cycles['LOSS']} "
        f"⏳{cycles['PENDING']} ➖{cycles['DRAW']} ❔{cycles['UNKNOWN']}",
        f"Первый: {wr(first)} · ✅{first['WIN']} ❌{first['LOSS']}",
    )


def report(root, strategy="all", now=None, *, segment="all", mode="combinations"):
    root = Path(root)
    now = time.time() if now is None else now
    rows, prices, _ = load_evidence(root, now, "consensus-shadow.db")
    unique = {}
    for row in rows:
        if strategy != "all" and row["experiment"]["strategy"] != strategy:
            continue
        if segment == "nearhour" and int(row["entry_at"]) % 3600 < 45 * 60:
            continue
        key = (row["symbol"], row["entry_at"], row["direction"])
        unique.setdefault(key, row)
    groups = defaultdict(list)
    archive = root / "data" / "market-history.db"
    for row in unique.values():
        if mode == "lag":
            key = lag_bucket(row, entry_price(row, prices, archive))
        else:
            key = "+".join(row.get("supporters", [])) or "Нет голосов"
            if row.get("opponents"):
                key += " · встречный сигнал"
        item = {}
        for limit in (4, 5):
            states, _, result = evaluate_cycle(
                dict(row, seconds=60), prices, now, archive, max_attempts=limit
            )
            item[limit] = (states, result)
        groups[key].append(item)
    title = "🧪 Запаздывание входа" if mode == "lag" else "🧪 Сочетания S1–S5"
    lines = [
        title,
        "Уникальные пара + минута + направление; M1",
        f"Входов: {len(unique)} · {strategy}",
        "4/5 — попытки всего. Исторические цены допустимы; это модель.",
    ]
    for key, items in sorted(groups.items(), key=lambda x: (-len(x[1]), x[0]))[:10]:
        four, first = metric(items, 4)
        five, _ = metric(items, 5)
        lines.extend(["", f"{key} · {len(items)}", first, four, five])
    if len(groups) > 10:
        lines.append(
            f"Ещё сочетаний: {len(groups) - 10}. Выбери отдельную стратегию для детализации."
        )
    if not groups:
        lines.append("Данных пока нет.")
    if mode == "lag":
        lines.append(
            "\nОт закрытия сигнальной свечи до входа; масштаб — медиана TR 20 свечей. Новые признаки собираются с обновления. Это диагностика после входа, не готовый фильтр."
        )
    else:
        lines.append(
            "\nПовторные записи стратегий объединены. Сочетания зависимы; сравнение исследовательское, без изменения основы."
        )
    return "\n".join(lines)


def lag_report(root, strategy="all", now=None, *, segment="all"):
    return report(root, strategy, now, segment=segment, mode="lag")


def single_entry_report(root, strategy="all", now=None, *, segment="all"):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from services.otc_consensus_refinement import money

    root = Path(root)
    now = time.time() if now is None else now
    rows, prices, _ = load_evidence(root, now, "consensus-shadow.db")
    unique = {}
    for r in rows:
        if not r["arms"].get("agreement"):
            continue
        if strategy != "all" and r["experiment"]["strategy"] != strategy:
            continue
        if segment == "nearhour" and int(r["entry_at"]) % 3600 < 45 * 60:
            continue
        unique.setdefault((r["symbol"], r["entry_at"], r["direction"]), r)
    groups = defaultdict(list)
    for r in unique.values():
        a, _, o = evaluate_cycle(
            dict(r, seconds=60),
            prices,
            now,
            root / "data/market-history.db",
            max_attempts=1,
        )
        day = datetime.fromtimestamp(r["entry_at"], ZoneInfo("Europe/Moscow")).strftime(
            "%d.%m.%Y"
        )
        item = (o, money(a, r["payout"], 1)[0])
        groups["Всего"].append(item)
        groups[day].append(item)
    lines = [
        "🧪 Согласование · один вход",
        "Уникальные входы, M1, без перекрытий. Ставка 100 ₽, выплата при сигнале.",
    ]
    for label, items in [("Всего", groups["Всего"])] + [
        (k, v) for k, v in groups.items() if k != "Всего"
    ][-7:]:
        c = Counter(o for o, p in items)
        known = c["WIN"] + c["LOSS"]
        wr = f"{100 * c['WIN'] / known:.1f}%" if known else "—"
        lines.extend(
            [
                "",
                f"{label}: WR {wr}",
                f"✅{c['WIN']} ❌{c['LOSS']} ➖{c['DRAW']} ❔{c['UNKNOWN']} ⏳{c['PENDING']}",
                f"Модель известных исходов: {sum(p for o, p in items):+.0f} ₽",
            ]
        )
    lines.append(
        "\nИстория существующего согласования, не новый тест. Ничья: 0 ₽; неизвестные/ожидающие не посчитаны как прибыль или убыток. Исполнение и доступность средств не моделируются."
    )
    return "\n".join(lines)
