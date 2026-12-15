"""Prospective admin report. Never publishes or modifies candidate outcomes."""

import json
import sqlite3
import time
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path

from services.otc_live_policy import MSK, entry_allowed, live_version
from services.otc_market import symbol_priority
from services.otc_rebound import VERSION, reconstruct
from services.otc_search_shadow import FILE
from services.otc_strategies_live import (
    evaluate_cycle,
    load_live_signals,
    settlement_prices,
)


def read(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def summary(c):
    n = c["WIN"] + c["LOSS"]
    wr = f"{100 * c['WIN'] / n:.1f}%" if n else "—"
    return f"WR {wr} · ✅{c['WIN']} ❌{c['LOSS']} ➖{c['DRAW']} ⏳{c['PENDING']} ❓{c['UNKNOWN']}"


def sequential(rows, filtered):
    unlock = 0
    for row in sorted(
        rows,
        key=lambda r: (
            r["entry_at"],
            symbol_priority(r["symbol"]),
            -r["payout"],
            r["symbol"],
        ),
    ):
        if row["entry_at"] < unlock or (filtered and not row["rebound"]["passed"]):
            continue
        unlock = row["entry_at"] + 240
        yield row


def report(root, now=None):
    now = time.time() if now is None else now
    data = Path(root) / "data"
    path = data / "community-cycles.db"
    if not (data / FILE).exists():
        return "Тесты ещё не запущены."
    with closing(read(data / FILE)) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='watch_epoch'"
        ).fetchone():
            return "Тесты ещё не запущены."
        started = db.execute("SELECT started FROM watch_epoch").fetchone()[0]
        priority = []
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='priority_epoch'"
        ).fetchone():
            since = db.execute("SELECT started FROM priority_epoch").fetchone()[0]
            ready, done, matches = db.execute(
                """SELECT count(*),count(checked),coalesce(sum(confirmed),0)
                   FROM watchlist WHERE observed>=? AND entry_at<=?""",
                (since, now),
            ).fetchone()
            priority.append(
                f"С приоритетом с {datetime.fromtimestamp(since, MSK):%d.%m %H:%M} · проверено {done}/{ready} · совпало {matches}"
            )
            misses = db.execute(
                """SELECT coalesce(s.reason,'нет записи'),count(*) FROM watchlist w
                   LEFT JOIN watch_skips s USING(entry_at)
                   WHERE w.observed>=? AND w.entry_at<=? AND w.checked IS NULL GROUP BY 1""",
                (since, now),
            ).fetchall()
            if misses:
                priority.append(
                    "Пропуски · " + " · ".join(f"{reason} {n}" for reason, n in misses)
                )
        total, checked, confirmed = db.execute(
            "SELECT count(*),count(checked),coalesce(sum(confirmed),0) FROM watchlist"
        ).fetchone()
        hits = db.execute("""SELECT t.symbol,t.entry_at,t.direction,t.outcome FROM trials t
            JOIN watchlist w ON t.entry_at=w.entry_at AND t.symbol=w.symbol AND t.direction=w.direction
            WHERE t.kind='outside' AND t.strategy='triple_agreement' AND w.confirmed=1""").fetchall()
    rows = []
    if path.exists():
        with closing(read(path)) as db:
            for (p,) in db.execute(
                """SELECT payload FROM candidates WHERE version='bb_reentry-cycles-v1'
              AND observed_at BETWEEN ? AND ? AND entry_at-observed_at BETWEEN 15 AND 20
              AND expires_at-entry_at=240""",
                (started, now),
            ):
                r = json.loads(p)
                if r.get("rebound", {}).get("version") == VERSION and entry_allowed(
                    r["entry_at"]
                ):
                    rows.append(dict(r, seconds=60))
    lines = [
        f"🧪 Новые тесты · с {datetime.fromtimestamp(started, MSK):%d.%m %H:%M} МСК",
        "M1 · до 4 попыток · только фон",
    ]
    prices = settlement_prices(path, rows, now)
    archive = data / "market-history.db"
    for label, filtered in [("S2 · контроль", False), ("S2 · отскок", True)]:
        c = Counter()
        for r in sequential(rows, filtered):
            attempts, _, result = evaluate_cycle(r, prices, now, max_attempts=4)
            if result == "UNKNOWN" and archive.is_file():
                with closing(read(archive)) as db:
                    attempts, _, result = reconstruct(db, r, prices, now)
                c["archive"] += int(result in ("WIN", "LOSS", "DRAW"))
            c[result] += 1
            if attempts:
                c["first_" + attempts[0]] += 1
        lines.extend(
            [
                "",
                label,
                summary(c),
                f"Первый вход ✅{c['first_WIN']} ❌{c['first_LOSS']} · восстановлено {c['archive']}",
            ]
        )
    live = {
        (r["raw_symbol"], r["entry_at"], r["direction"])
        for r in load_live_signals(data / "community-live.db", started)
        if r["strategy"] == "triple_agreement"
        and r["version"] == live_version("triple_agreement")
    }
    extra = Counter(v for s, t, d, v in hits if (s, t, d) not in live)
    lines.extend(
        [
            "",
            "🔎 Трио · повторная проверка вне пятёрки",
            f"Предварительно {total} · проверено {checked} · совпало {confirmed}",
            f"Дополнительно к {len(live)} тройкам основы · {sum(extra.values())}",
            summary(extra),
            *priority,
            "Эти тройки уже входят в «Вне пятёрки». Итог по открытиям свечей.",
            "S2 сравнивается без пересечений внутри каждой группы. Пропуски и ничьи исключены из WR.",
        ]
    )
    return "\n".join(lines)
