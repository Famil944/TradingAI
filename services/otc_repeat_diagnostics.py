"""Prospective repeat checks only. Never changes live attempts or sends signals.

Closed-bar rationale: https://www.tradingview.com/pine-script-docs/concepts/repainting/
Stored checks are conditional plans: the previous attempt may not have ended yet.
Only later reports select checks for attempts actually needed after LOSS.
"""

import asyncio
import json
import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

from services.otc_delivery_guard import check_data


class RepeatDiagnostics:
    def __init__(self, path, now=None):
        self.path = Path(path)
        with closing(sqlite3.connect(self.path, timeout=3)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS repeat_checks("
                "symbol TEXT,entry_at REAL,direction TEXT,step INTEGER,"
                "observed_at REAL,recorded_at REAL,payload TEXT,"
                "PRIMARY KEY(symbol,entry_at,direction,step))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS repeat_meta(key TEXT PRIMARY KEY,value REAL)"
            )
            db.execute(
                "INSERT OR IGNORE INTO repeat_meta VALUES('started_at',?)",
                (time.time() if now is None else now,),
            )
            db.commit()
        self.last_scan = 0

    def scan(self, rows, snapshot, now):
        from services.otc_consensus_shadow import votes_for

        target = int(now) // 60 * 60 + 60
        if snapshot is None or not 15 <= target - now <= 20:
            return []
        histories, _, _, _ = snapshot
        results = {}
        for row in rows:
            if not row.get("arms", {}).get("agreement"):
                continue
            offset = (target - row["entry_at"]) / 60
            if offset not in (1, 2, 3, 4):
                continue
            step = int(offset) + 1
            key = (row["symbol"], row["entry_at"], row["direction"], step)
            if key in results:
                continue
            probe = dict(row, entry_at=target, feature_asof=target - 60)
            if check_data(probe, snapshot, now) is not None:
                continue
            _, votes = votes_for(histories[row["symbol"]], target - 60)
            supporters = [s for s, v in votes.items() if v == row["direction"]]
            opponents = [s for s, v in votes.items() if v and v != row["direction"]]
            from services.otc_structure_exit import check
            closed = [b for b in histories[row["symbol"]] if b.time+60 <= target-60]
            structural = check(row, closed, target-60)
            results[key] = dict(
                symbol=row["symbol"],
                entry_at=row["entry_at"],
                direction=row["direction"],
                step=step,
                target=target,
                observed_at=now,
                feature_asof=target - 60,
                votes=votes,
                supporters=supporters,
                opponents=opponents,
                agreement=len(supporters) >= 2 and not opponents,
                structure_exit=structural,
            )
        return list(results.values())

    def record(self, checks, now):
        with closing(sqlite3.connect(self.path, timeout=3)) as db:
            for c in checks:
                if not 15 <= c["target"] - now <= 20 or c["observed_at"] > now:
                    continue
                db.execute(
                    "INSERT OR IGNORE INTO repeat_checks VALUES(?,?,?,?,?,?,?)",
                    (
                        c["symbol"],
                        c["entry_at"],
                        c["direction"],
                        c["step"],
                        c["observed_at"],
                        now,
                        json.dumps(c, ensure_ascii=False),
                    ),
                )
            db.commit()

    async def collect(self, observer, session, cycles):
        now = observer.clock()
        target = int(now) // 60 * 60 + 60
        if not (
            session.running()
            and cycles.enabled
            and session.transport == "live"
            and observer.snapshot is not None
            and 15 <= target - now <= 20
            and now - self.last_scan >= 1
        ):
            return
        self.last_scan = now
        h, a, q, end = observer.snapshot
        frozen = ({s: list(b) for s, b in h.items()}, dict(a), dict(q), end)
        rows = await asyncio.to_thread(observer.journal.pending_future, now)
        checks = await asyncio.to_thread(self.scan, rows, frozen, now)
        actual = observer.clock()
        checks = [
            c
            for c in checks
            if check_data(
                dict(
                    c,
                    entry_at=c["target"],
                    expires_at=c["entry_at"] + 300,
                    cycle_seconds=60,
                ),
                observer.snapshot,
                actual,
            )
            is None
        ]
        await asyncio.to_thread(self.record, checks, actual)


def report(root, strategy="all", now=None, *, segment="all"):
    from services.otc_quality_recovery import load_evidence
    from services.otc_strategies_live import evaluate_cycle

    root = Path(root)
    now = time.time() if now is None else now
    path = root / "data" / "consensus-shadow.db"
    rows, prices, _ = load_evidence(root, now, path.name)
    checks = {}
    started = now
    if path.exists():
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as db:
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='repeat_checks'"
            ).fetchone():
                meta = db.execute(
                    "SELECT value FROM repeat_meta WHERE key='started_at'"
                ).fetchone()
                if meta:
                    started = meta[0]
                for s, t, d, step, observed, recorded, payload in db.execute(
                    "SELECT * FROM repeat_checks"
                ):
                    c = json.loads(payload)
                    if (
                        observed <= recorded <= now
                        and 15 <= c["target"] - recorded <= 20
                    ):
                        checks[(s, t, d, step)] = c
    first = started
    unique = {}
    for r in rows:
        if not r["arms"].get("agreement") or r["entry_at"] < first:
            continue
        if strategy != "all" and r["experiment"]["strategy"] != strategy:
            continue
        if segment == "nearhour" and int(r["entry_at"]) % 3600 < 45 * 60:
            continue
        unique.setdefault((r["symbol"], r["entry_at"], r["direction"]), r)
    counts = {i: Counter() for i in (2, 3, 4, 5)}
    for key, r in unique.items():
        states, _, _ = evaluate_cycle(
            dict(r, seconds=60),
            prices,
            now,
            root / "data/market-history.db",
            max_attempts=5,
        )
        for step in (2, 3, 4, 5):
            if len(states) < step - 1 or any(x != "LOSS" for x in states[: step - 1]):
                continue
            if now < r["entry_at"] + (step - 1) * 60:
                continue
            c = counts[step]
            c["needed"] += 1
            check = checks.get((*key, step))
            if check is None:
                c["missing"] += 1
                continue
            c["checked"] += 1
            c["agreement"] += int(check["agreement"])
            c["opposing"] += int(bool(check["opponents"]))
            c["silent"] += int(not check["opponents"] and not check["agreement"])
    lines = [
        "🔎 Проверка перед перекрытиями",
        "Исходное согласование · уникальные входы",
        "Сбор до попытки, за 15–20 секунд. Только закрытые свечи.",
    ]
    for step, c in counts.items():
        lines.extend(
            [
                "",
                f"Попытка {step}: нужна {c['needed']}, проверена {c['checked']}",
                f"Согласование сохранилось: {c['agreement']} · встречный сигнал: {c['opposing']}",
                f"Недостаточно подтверждений: {c['silent']} · нет проверки: {c['missing']}",
            ]
        )
    lines.append(
        "\nЭто сбор причин, а не новый фильтр. Ничья/❔/WIN останавливают цикл. Отсутствие проверки не считается разрешением входить. Основные сигналы не изменены."
    )
    return "\n".join(lines)
