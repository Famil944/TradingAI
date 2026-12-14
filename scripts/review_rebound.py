"""Read-only M1 research. Run python -m scripts.review_rebound from project root."""

import json
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path

from services.otc_live_policy import LIVE_VERSION, MSK, entry_allowed
from services.otc_market import symbol_priority
from services.otc_rebound import rebound, reconstruct, watch
from services.otc_strategies_live import evaluate_cycle, settlement_prices


def review(root, *, now=None, audit=None):
    now = time.time() if now is None else now
    data = root / "data"
    path = data / "community-cycles.db"
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = [
            json.loads(p)
            for (p,) in db.execute(
                """SELECT payload FROM candidates WHERE version='bb_reentry-cycles-v1'
            AND expires_at-entry_at=240 AND entry_at-observed_at BETWEEN 15 AND 20
            AND entry_at+240<=? ORDER BY entry_at""",
                (now,),
            )
        ]
        triples = set(
            db.execute(
                "SELECT symbol,entry_at FROM candidates WHERE version=?",
                (LIVE_VERSION,),
            )
        )
    rows = [dict(r, seconds=60) for r in rows if entry_allowed(r["entry_at"])]
    rows.sort(
        key=lambda r: (
            r["entry_at"],
            symbol_priority(r["symbol"]),
            -r["payout"],
            r["symbol"],
        )
    )
    unlock = defaultdict(int)
    prices = settlement_prices(path, rows, now)
    counts = defaultdict(Counter)
    split = datetime(2026, 12, 12, tzinfo=MSK).timestamp()
    with closing(
        sqlite3.connect(
            (data / "market-history.db").resolve().as_uri() + "?mode=ro", uri=True
        )
    ) as db:
        db.row_factory = sqlite3.Row
        for r in rows:
            symbol, entry = r["symbol"], r["entry_at"]
            period = "later" if entry >= split else "earlier"
            cutoff = entry - 60
            bars = db.execute(
                """SELECT * FROM bars WHERE symbol=? AND time>=? AND time<?
                AND revisions=0 AND first_observed<=? ORDER BY time""",
                (symbol, cutoff - 25 * 60, cutoff, r["observed_at"]),
            ).fetchall()
            signal = rebound(bars, cutoff)
            if signal is None:
                counts[period, "missing"]["skipped"] += 1
                continue
            groups = ["S2"]
            if signal["rebound"] == r["direction"]:
                groups.append("S2+rebound")
            if entry >= split:
                available = [
                    b for b in bars if b["first_observed"] <= r["observed_at"] - 60
                ]
                ready = watch(available, cutoff - 60) == r["direction"]
                if ready:
                    groups.append("watch_S2")
            if entry >= split and (symbol, entry) in triples:
                groups.append("triple")
                if ready:
                    groups.append("watchable")
            for name in ("S2", "S2+rebound"):
                if name in groups and entry >= unlock[name]:
                    unlock[name] = entry + 240
                    groups.append(name + "_sequential")
            attempts, _, outcome = evaluate_cycle(r, prices, now, max_attempts=4)
            if outcome == "UNKNOWN":
                attempts, evidence, outcome = reconstruct(db, r, prices, now)
                if audit is not None:
                    audit.append(
                        dict(
                            symbol=symbol,
                            entry=entry,
                            direction=r["direction"],
                            groups=groups,
                            period=period,
                            evidence=evidence,
                            result=outcome,
                        )
                    )
                if outcome in ("WIN", "LOSS", "DRAW"):
                    for group in groups:
                        counts[period, group]["recovered"] += 1
            for group in groups:
                c = counts[period, group]
                c[outcome] += 1
                c["first_" + attempts[0]] += 1
    return counts


if __name__ == "__main__":
    for key, counts in sorted(review(Path(".")).items()):
        print(*key, dict(counts))
