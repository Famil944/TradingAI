"""Presentation of full three-attempt cycles, never broker trade executions."""
from collections import Counter
from services.otc_attempts import attempt_limit

from services.otc_public_stats import _attempts, metrics


def cycle_summary(rows):
    summary = metrics(rows)
    stages = Counter()
    for row in rows:
        attempts = _attempts(row.get("attempts", []))
        if row["outcome"] == "WIN" and attempts and attempts[-1] == "WIN":
            if len(attempts) <= 5:
                stages[len(attempts)] += 1
    count = max([4 if not rows else 3]+[max(attempt_limit(r),len(r.get("attempts",[]))) for r in rows])
    summary["stages"] = [stages[i] for i in range(1,count+1)]
    summary["unclassified_wins"] = summary["win"] - sum(stages.values())
    return summary


def cycle_block(title, rows, *, detailed=False):
    m = cycle_summary(rows)
    rate = f"{m['wr']:.1f}%" if m["known"] else "—"
    count=len(m["stages"])
    lines = [title, f"WR цикла ×{count}: {rate} · завершено {m['known']}",
             f"✅ Победы: {m['win']} · ❌ Поражения: {m['loss']}"]
    first = Counter(r['attempts'][0] for r in rows if r.get('attempts'))
    known = first['WIN'] + first['LOSS']
    first_rate = f"{100*first['WIN']/known:.1f}%" if known else '—'
    lines.append(f"Первый вход: {first_rate} · ✅ {first['WIN']} / ❌ {first['LOSS']}")
    names=("① Первая", "② Вторая", "③ Третья", "④ Четвёртая", "⑤ Пятая")
    if detailed:
        lines.extend(["", "Победная попытка:"]+[f"{names[i]} — {v}" for i,v in enumerate(m["stages"])])
    else:
        lines.append("Победы: "+" · ".join(f"{i+1}: {v}" for i,v in enumerate(m["stages"])))
    if m["unclassified_wins"]:
        lines.append(f"Победы без номера попытки: {m['unclassified_wins']}")
    lines.append(f"⏳ В работе {m['pending']} · ➖ Ничьи {m['draw']} · ❔ Нет данных {m['unknown']}")
    if detailed:
        lines.extend(["", f"Всего опубликовано: {m['total']}",
                      f"Основа WR: {m['win']} / {m['known']} завершённых WIN/LOSS"])
    return "\n".join(lines)


def cycle_compact(title, rows):
    m = cycle_summary(rows)
    rate = f"{m['wr']:.1f}%" if m["known"] else "—"
    first = Counter(r['attempts'][0] for r in rows if r.get('attempts'))
    known = first['WIN'] + first['LOSS']
    first_rate = f"{100*first['WIN']/known:.1f}%" if known else '—'
    return (f"{title} · {rate} · ✅ {m['win']} / ❌ {m['loss']}"
            f"\nПервый вход: {first_rate} · ✅ {first['WIN']} / ❌ {first['LOSS']}"
            f"\n⏳ {m['pending']} · ➖ {m['draw']} · ❔ {m['unknown']}")


def expiry_lines(rows):
    lines = ["По экспирациям · WR полного цикла:"]
    for seconds in (60, 120, 300, 900):
        m = metrics([r for r in rows if r["seconds"] == seconds])
        rate = f"{m['wr']:.1f}%" if m["known"] else "—"
        lines.append(f"M{seconds // 60} · {rate} · ✅ {m['win']} / ❌ {m['loss']} · завершено {m['known']}")
    return "\n".join(lines)
