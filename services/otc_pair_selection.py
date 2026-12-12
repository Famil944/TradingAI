"""Frozen prospective pair ranking. Same pools/times/slots for both selectors.

One pair per four-minute experimental slot; this is not the live per-strategy
portfolio. Save every eligible agreement candidate before its outcome exists.
Scores are geometric heuristics, never fitted win probabilities.
"""

import asyncio
import json
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from statistics import mean, pstdev

from services.otc_candidate_research import CandidateJournal
from services.otc_consensus_refinement import money
from services.otc_consensus_shadow import votes_for
from services.otc_delivery_guard import check_data
from services.otc_market import symbol_priority
from services.otc_ml.features import ema_series
from services.otc_quality_recovery import load_evidence
from services.otc_quality_shadow import QualityShadow
from services.otc_strategies_live import evaluate_cycle
from services.otc_strategy import atr

VERSION = "pair-geometry-selection-v1"


def clip(value):
    return max(0.0, min(1.0, value))


def geometry(bars, direction, supporters):
    bars = bars[-250:]
    last = bars[-1]
    scale = atr(bars, 14)
    span = last.high - last.low
    if not scale or scale <= 0 or span <= 0:
        return 0.0, {}
    up = direction == "UP"
    position = (last.close - last.low) / span if up else (last.high - last.close) / span
    wick = (
        (min(last.open, last.close) - last.low) / span
        if up
        else (last.high - max(last.open, last.close)) / span
    )
    components = {}
    for method in supporters:
        detail = dict(close_position=clip(position))
        if method in ("S1", "S5"):
            detail["rejection_wick"] = clip(wick)
        elif method == "S2":
            values = [b.close for b in bars[-20:]]
            mid = mean(values)
            dev = pstdev(values)
            depth = last.close - (mid - 2 * dev) if up else (mid + 2 * dev) - last.close
            detail["band_reentry"] = clip(depth / scale)
        elif method == "S3":
            distances = []
            for distance in (1, 2, 3):
                index = len(bars) - 1 - distance
                prior = bars[index - 20 : index]
                level = max(b.high for b in prior) if up else min(b.low for b in prior)
                valid = (
                    (
                        bars[index].close > level
                        and last.close > level
                        and all(b.close > level for b in bars[index + 1 : -1])
                    )
                    if up
                    else (
                        bars[index].close < level
                        and last.close < level
                        and all(b.close < level for b in bars[index + 1 : -1])
                    )
                )
                if valid:
                    distances.append(
                        abs((last.low if up else last.high) - level) / scale
                    )
            detail["retest_proximity"] = clip(1 - min(distances)) if distances else 0.0
        elif method == "S4":
            fast = ema_series([b.close for b in bars], 9)[-1]
            detail["ema_touch"] = clip(
                1 - abs((last.low if up else last.high) - fast) / scale
            )
        detail["score"] = mean(detail.values())
        components[method] = detail
    # S1/S2 share a family; they do not get two votes in the aggregate score.
    families = defaultdict(list)
    for method, detail in components.items():
        families["bollinger" if method in ("S1", "S2") else method].append(
            detail["score"]
        )
    return 100 * mean(mean(v) for v in families.values()), components


def candidates(snapshot, now):
    entry = int(now) // 60 * 60 + 60
    if snapshot is None or not 15 <= entry - now <= 20:
        return []
    history, assets, _, _ = snapshot
    pool = []
    for symbol, minutes in history.items():
        base = dict(
            symbol=symbol,
            entry_at=entry,
            expires_at=entry + 240,
            cycle_seconds=60,
            feature_asof=entry - 60,
            observed_at=now,
            gates={"cycle": True},
        )
        if check_data(base, snapshot, now) is not None:
            continue
        closed = [b for b in minutes if b.time + 60 <= entry - 60]
        _, votes = votes_for(closed, entry - 60)
        active = [v for v in votes.values() if v]
        if len(active) < 2 or len(set(active)) != 1:
            continue
        direction = active[0]
        supporters = [s for s, v in votes.items() if v == direction]
        score, components = geometry(closed, direction, supporters)
        asset = assets[symbol]
        pool.append(
            dict(
                base,
                name=asset.name or symbol,
                payout=asset.payout,
                direction=direction,
                version=VERSION,
                votes=votes,
                supporters=supporters,
                score=score,
                components=components,
                experiment=dict(
                    version=VERSION,
                    strategy="PAIR",
                    cycle_seconds=60,
                    attempts=4,
                    shadow_only=True,
                ),
            )
        )
    if not pool:
        return []

    def priority(r):
        return (symbol_priority(r["symbol"]), -r["payout"], r["symbol"])

    control = min(pool, key=priority)["symbol"]
    quality = min(pool, key=lambda r: (-r["score"], *priority(r)))["symbol"]
    for r in pool:
        r["arms"] = dict(
            priority=r["symbol"] == control, geometry=r["symbol"] == quality
        )
        r["pool_size"] = len(pool)
    return sorted(pool, key=priority)


class PairJournal:
    def __init__(self, path):
        self.path = Path(path)
        self.candidates = CandidateJournal(path)
        with closing(sqlite3.connect(path, timeout=3)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS pair_slots(entry_at REAL PRIMARY KEY,expires_at REAL)"
            )
            db.commit()

    def record(self, rows):
        if not rows:
            return []
        entry = rows[0]["entry_at"]
        end = rows[0]["expires_at"]
        if any(
            r["entry_at"] != entry
            or r["expires_at"] != end
            or r["pool_size"] != len(rows)
            for r in rows
        ) or any(
            sum(bool(r["arms"][a]) for r in rows) != 1 for a in ("priority", "geometry")
        ):
            raise ValueError("Incomplete paired candidate pool")
        with closing(sqlite3.connect(self.path, timeout=3)) as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM pair_slots WHERE entry_at<? AND expires_at>?",
                (end, entry),
            ).fetchone():
                return []
            db.execute("INSERT INTO pair_slots VALUES(?,?)", (entry, end))
            for r in rows:
                db.execute(
                    "INSERT INTO candidates VALUES(?,?,?,?,?,?)",
                    (
                        r["version"],
                        r["symbol"],
                        entry,
                        end,
                        r["observed_at"],
                        json.dumps(r, ensure_ascii=False, allow_nan=False),
                    ),
                )
            db.commit()
        return rows

    def pending_future(self, now):
        with closing(sqlite3.connect(self.path, timeout=3)) as db:
            return [
                json.loads(p)
                for (p,) in db.execute(
                    "SELECT payload FROM candidates WHERE expires_at>?", (now,)
                )
            ]


class PairSelectionShadow(QualityShadow):
    filename = "pair-selection-shadow.db"
    label = "Paired instrument geometry v1"

    def __init__(self, root, clock=time.time):
        super().__init__(root, clock=clock)
        self.journal = PairJournal(self.journal.path)

    async def tick(self, session, cycles):
        now = self.clock()
        if now >= self.next_flush:
            self.next_flush = now + 2
            await self.flush()
        if not getattr(self, 'collect_enabled', True):
            return
        entry = int(now) // 60 * 60 + 60
        if not (
            session.running()
            and cycles.enabled
            and session.transport == "live"
            and self.snapshot is not None
            and 15 <= entry - now <= 20
            and now >= self.next_scan_at
        ):
            return
        self.next_scan_at = now + 1
        h, a, q, end = self.snapshot
        frozen = ({s: list(b) for s, b in h.items()}, dict(a), dict(q), end)
        rows = await asyncio.to_thread(candidates, frozen, now)
        actual = self.clock()
        # Reject the WHOLE window if any member goes stale; never drop only a loser.
        if not 15 <= entry - actual <= 20 or any(
            check_data(r, self.snapshot, actual) is not None for r in rows
        ):
            return
        rows = [dict(r, observed_at=actual) for r in rows]
        accepted = await asyncio.to_thread(self.journal.record, rows)
        self.sampler.register(accepted, self.clock())


def report(root, strategy="all", now=None, *, segment="all"):
    root = Path(root)
    now = time.time() if now is None else now
    rows, prices, _ = load_evidence(root, now, PairSelectionShadow.filename)
    rows = [
        r
        for r in rows
        if r.get("version") == VERSION
        and (segment != "nearhour" or int(r["entry_at"]) % 3600 >= 45 * 60)
    ]
    selections = {a: {} for a in ("priority", "geometry")}
    cache = {}
    for r in rows:
        key = (r["symbol"], r["entry_at"])
        a, _, o = evaluate_cycle(
            dict(r, seconds=60),
            prices,
            now,
            root / "data/market-history.db",
            max_attempts=4,
        )
        cache[key] = (a, o)
        for arm in selections:
            if r["arms"][arm]:
                selections[arm][r["entry_at"]] = r
    lines = [
        "🧪 Выбор пары · M1 ×4",
        f"Окон: {len(selections['priority'])}; сохранено кандидатов: {len(rows)}",
        "Одна пара на общее 4-минутное окно. Контроль — текущий порядок приоритетов среди согласованных пар.",
    ]
    for arm, title in [
        ("priority", "Приоритет пар"),
        ("geometry", "Качество паттерна"),
    ]:
        c = Counter()
        first = Counter()
        net = one = 0
        for r in selections[arm].values():
            a, o = cache[(r["symbol"], r["entry_at"])]
            c[o] += 1
            if a:
                first[a[0]] += 1
            net += money(a, r["payout"], 4)[0]
            one += money(a[:1], r["payout"], 1)[0]

        def wr(c):
            n = c["WIN"] + c["LOSS"]
            return f"{100 * c['WIN'] / n:.1f}%" if n else "—"

        lines.extend(
            [
                "",
                title,
                f"Первый: {wr(first)} · ✅{first['WIN']} ❌{first['LOSS']}",
                f"Цикл: {wr(c)} · ✅{c['WIN']} ❌{c['LOSS']} ➖{c['DRAW']} ❔{c['UNKNOWN']} ⏳{c['PENDING']}",
                f"Модель известных ставок: один вход {one:+.0f} ₽; ×4 {net:+.0f} ₽",
            ]
        )
    paired = []
    different = 0
    for entry, left in selections["priority"].items():
        right = selections["geometry"].get(entry)
        if right is None:
            continue
        different += left["symbol"] != right["symbol"]
        la, lo = cache[(left["symbol"], entry)]
        ra, ro = cache[(right["symbol"], entry)]
        if lo in ("WIN", "LOSS", "DRAW") and ro in ("WIN", "LOSS", "DRAW"):
            paired.append(
                money(ra, right["payout"], 4)[0] - money(la, left["payout"], 4)[0]
            )
    lines.extend(
        [
            "",
            f"Разный выбор: {different} окон.",
            f"На {len(paired)} общих завершённых окнах разница ×4: {sum(paired):+.0f} ₽.",
            "Оценка 0–100 — геометрия паттерна, не вероятность победы. Правила v1 фиксированы до исходов.",
            "Ставки 100→250→625→1562,50; выплата при сигнале. Частичные суммы не итоговый баланс. Только фон, без проверки исполнения и доступности средств.",
        ]
    )
    return "\n".join(lines)
