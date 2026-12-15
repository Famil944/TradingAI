"""Prospective search experiments. No Telegram sends, claims or stream changes."""

import asyncio
import logging
import sqlite3
import time
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path

from services.otc_consensus_shadow import votes_for
from services.otc_live_policy import MSK, entry_allowed, live_version
from services.otc_market import EXCLUDED_SYMBOLS, symbol_priority
from services.otc_pair_rotation import usable_history
from services.otc_rebound import candles, watch
from services.otc_strategies_live import (
    evaluate_cycle,
    load_live_signals,
    settlement_prices,
)

LOG = logging.getLogger(__name__)
FILE = "search-shadow-v1.db"
LABELS = {"bb_reentry": "S2", "exhaustion": "S5", "triple_agreement": "Трио"}


def opportunities(bars, entry):
    cutoff = entry - 60
    closed = [b for b in bars if b.time + 60 <= cutoff]
    if not usable_history(closed, cutoff) or closed[-1].time + 60 != cutoff:
        return None
    _, votes = votes_for(closed, cutoff)
    result = {}
    for code, method in (("S2", "bb_reentry"), ("S5", "exhaustion")):
        direction = votes.get(code)
        if direction:
            result[method] = direction
    if (
        votes.get("S1")
        and votes["S1"] == votes.get("S2") == votes.get("S5")
        and not votes.get("S3")
        and not votes.get("S4")
    ):
        result["triple_agreement"] = votes["S1"]
    return result


def quota_ok(plan, now, config):
    if plan.per != "day" or not 0 < plan.resets - now <= 86400:
        return False
    # Keep the entire projected foreground workload plus a fixed cushion.
    hourly = 3600 / max(15, config.catalogue_refresh_seconds) + 110 + 20 + 30
    return (
        plan.remaining
        > max(500, config.pair_rotation_quota_reserve)
        + hourly * (plan.resets - now) / 3600
        + 2
    )


def next_symbol(catalogue, active, closed, seen, now):
    options = [
        a
        for a in catalogue
        if a.symbol not in active
        and a.symbol not in closed
        and a.symbol not in EXCLUDED_SYMBOLS
        and a.is_otc
        and a.open is True
        and a.observed_at is not None
        and 0 <= now - a.observed_at <= 60
        and a.payout is not None
        and 90 <= a.payout <= 100
    ]
    return min(
        options,
        key=lambda a: (
            seen.get(a.symbol, 0),
            symbol_priority(a.symbol),
            -a.payout,
            a.symbol,
        ),
        default=None,
    )


class Search:
    def __init__(self, root, clock=time.time):
        self.clock = clock
        self.root = Path(root)
        self.path = self.root / "data" / FILE
        self.path.parent.mkdir(exist_ok=True, parents=True)
        self.wake = 0
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS epoch(id INTEGER PRIMARY KEY,started REAL);
            CREATE TABLE IF NOT EXISTS calls(at REAL, symbol TEXT, kind TEXT);
            CREATE INDEX IF NOT EXISTS calls_at ON calls(at);
            CREATE TABLE IF NOT EXISTS checked(entry_at INTEGER PRIMARY KEY,symbol TEXT);
            CREATE TABLE IF NOT EXISTS watch_epoch(id INTEGER PRIMARY KEY,started REAL);
            CREATE TABLE IF NOT EXISTS watchlist(entry_at INTEGER PRIMARY KEY,symbol TEXT,
                direction TEXT,observed REAL,checked REAL,confirmed INTEGER);
            CREATE TABLE IF NOT EXISTS priority_epoch(id INTEGER PRIMARY KEY,started REAL);
            CREATE TABLE IF NOT EXISTS watch_skips(entry_at INTEGER PRIMARY KEY,reason TEXT);
            CREATE TABLE IF NOT EXISTS trials(
            kind TEXT, strategy TEXT, symbol TEXT, entry_at INTEGER,
            direction TEXT, observed REAL, outcome TEXT DEFAULT 'PENDING',
            PRIMARY KEY(kind,strategy,entry_at));
            """)
            db.execute("INSERT OR IGNORE INTO epoch VALUES(1,?)", (clock(),))
            db.execute("INSERT OR IGNORE INTO watch_epoch VALUES(1,?)", (clock(),))
            db.execute("INSERT OR IGNORE INTO priority_epoch VALUES(1,?)", (clock(),))
            self.started = db.execute("SELECT started FROM epoch").fetchone()[0]
            self.seen = dict(
                db.execute(
                    "SELECT symbol,max(at) FROM calls WHERE kind='scan' GROUP BY symbol"
                )
            )
        self.last = max(self.seen.values(), default=0)

    def after_win(self, row, conflict, observed):
        method = row["experiment"]["method"]
        entry = row["entry_at"]
        if (
            conflict["origin"] != "scoped"
            or method not in LABELS
            or row["experiment"]["cycle_seconds"] != 60
            or row["expires_at"] != entry + 240
            or not 15 <= entry - observed <= 20
            or not entry_allowed(entry)
        ):
            return
        path = self.root / "data/community-live.db"
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.3)
        ) as live:
            previous = live.execute(
                """SELECT 1 FROM signals WHERE strategy=? AND version=? AND symbol=?
                AND entry_at=? AND expires_at=? AND seconds=60 AND sent_at IS NOT NULL
                AND outcome='WIN' AND resolved_at<=? AND expires_at>?""",
                (
                    method,
                    live_version(method),
                    conflict["symbol"],
                    conflict["entry_at"],
                    conflict["expires_at"],
                    observed,
                    entry,
                ),
            ).fetchone()
        if previous:
            self.save(
                "early", entry, row["symbol"], {method: row["direction"]}, observed
            )

    def followup(self, entry):
        with closing(sqlite3.connect(self.path, timeout=0.4)) as db:
            return db.execute(
                "SELECT symbol,direction FROM watchlist WHERE entry_at=? AND checked IS NULL",
                (entry,),
            ).fetchone()

    def save(self, kind, entry, symbol, signals, now, *, prediction=None, follow=False):
        with closing(sqlite3.connect(self.path, timeout=0.4)) as db, db:
            if kind == "outside":
                db.execute("INSERT OR IGNORE INTO checked VALUES(?,?)", (entry, symbol))
                if follow:
                    db.execute(
                        "UPDATE watchlist SET checked=?,confirmed=? WHERE entry_at=? AND symbol=?",
                        (now, int("triple_agreement" in signals), entry, symbol),
                    )
                elif prediction and entry_allowed(entry + 60):
                    db.execute(
                        "INSERT OR IGNORE INTO watchlist(entry_at,symbol,direction,observed) VALUES(?,?,?,?)",
                        (entry + 60, symbol, prediction, now),
                    )
            db.executemany(
                "INSERT OR IGNORE INTO trials(kind,strategy,symbol,entry_at,direction,observed) VALUES(?,?,?,?,?,?)",
                [(kind, s, symbol, entry, d, now) for s, d in signals.items()],
            )

    def due(self, now):
        with closing(sqlite3.connect(self.path, timeout=0.4)) as db, db:
            db.execute(
                "UPDATE trials SET outcome='UNKNOWN' WHERE kind='outside' AND outcome='PENDING' AND entry_at<?",
                (now - 3600,),
            )
            return db.execute(
                """SELECT symbol,entry_at FROM trials WHERE kind='outside' AND outcome='PENDING'
            AND entry_at+300<=? AND NOT EXISTS (SELECT 1 FROM calls WHERE kind='result'
            AND calls.symbol=trials.symbol AND at>?) ORDER BY entry_at LIMIT 1""",
                (now, now - 90),
            ).fetchone()

    def skip(self, entry, reason):
        with closing(sqlite3.connect(self.path, timeout=0.4)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO watch_skips VALUES(?,?)", (entry, reason)
            )

    def charge(self, now, symbol, kind):
        with closing(sqlite3.connect(self.path, timeout=0.4)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if (
                db.execute(
                    "SELECT count(*) FROM calls WHERE at>?", (now - 3600,)
                ).fetchone()[0]
                >= {"scan": 42, "watch": 43, "result": 45}[kind]
            ):
                return False
            db.execute("INSERT INTO calls VALUES(?,?,?)", (now, symbol, kind))
            return True

    def settle(self, symbol, bars, now):
        prices = {(symbol, b.time): b.open for b in bars if b.time + 60 <= now}
        with closing(sqlite3.connect(self.path, timeout=0.4)) as db, db:
            db.row_factory = sqlite3.Row
            for r in db.execute(
                """SELECT rowid,* FROM trials WHERE kind='outside' AND symbol=?
                AND outcome='PENDING' AND entry_at+300<=?""",
                (symbol, now),
            ).fetchall():
                _, _, state = evaluate_cycle(
                    dict(r, seconds=60), prices, now, max_attempts=4
                )
                if state != "PENDING":
                    db.execute(
                        "UPDATE trials SET outcome=? WHERE rowid=?", (state, r["rowid"])
                    )

    async def step(self, session, provider):
        now = self.clock()
        if not (
            session.running()
            and session.transport == "live"
            and session.last_tick is not None
            and 0 <= now - session.last_tick <= 8
            and 6 <= now % 60 <= 25
        ):
            return
        entry = int(now // 60) * 60 + 60
        target = (
            await asyncio.to_thread(self.followup, entry)
            if entry_allowed(entry)
            else None
        )
        due = await asyncio.to_thread(self.due, now)
        if due:
            await self.fetch(session, provider, entry, due[0], "result")
            if not target:
                return
            now = self.clock()
        if not entry_allowed(entry):
            return
        if target:
            try:
                reason = await self.fetch(
                    session, provider, entry, target[0], "watch", target[1]
                )
            except Exception:
                await asyncio.to_thread(self.skip, entry, "ошибка запроса или расчёта")
                raise
            if reason is None:
                return
            await asyncio.to_thread(self.skip, entry, reason)
            if due or reason != "пара недоступна":
                return
        if now // 60 - self.last // 60 < (1 if self.wake > self.last else 2):
            return
        asset = next_symbol(
            session.provider.catalogue.values(),
            session.active_symbols,
            session.provider.closed_symbols,
            self.seen,
            now,
        )
        if asset:
            await self.fetch(session, provider, entry, asset.symbol, "scan")

    async def fetch(self, session, provider, entry, symbol, kind, expected=None):
        now = self.clock()
        if (
            now >= entry - 32
            or not session.running()
            or session.transport != "live"
            or session.last_tick is None
            or not 0 <= now - session.last_tick <= 8
        ):
            return "окно или поток"
        if kind == "watch":
            asset = session.provider.catalogue.get(symbol)
            if not asset or not next_symbol(
                [asset],
                session.active_symbols,
                session.provider.closed_symbols,
                {},
                now,
            ):
                return "пара недоступна"
        plan = await provider.usage()
        now = self.clock()
        if not quota_ok(plan, now, session.config):
            return "дневной резерв"
        if now >= entry - 32 or not session.running():
            return "окно или поток"
        if not await asyncio.to_thread(self.charge, now, symbol, kind):
            return "часовой лимит"
        if kind != "result":
            provider.closed_symbols.discard(symbol)
        if kind == "scan":
            self.last = now
            self.seen[symbol] = now
        bars = await provider.candles(symbol, now)
        if kind == "result":
            await asyncio.to_thread(self.settle, symbol, bars, self.clock())
            return
        signals = await asyncio.to_thread(opportunities, bars, entry)
        prediction = None
        if kind == "watch":
            if signals is not None:
                signals = {
                    k: v
                    for k, v in signals.items()
                    if k == "triple_agreement" and v == expected
                }
        elif signals is not None:
            prediction = watch(candles(bars, entry - 60), entry - 60)
        observed = self.clock()
        if (
            signals is None
            or observed > entry - 20
            or symbol in session.active_symbols
            or symbol in provider.closed_symbols
            or not session.running()
            or session.last_tick is None
            or not 0 <= observed - session.last_tick <= 8
        ):
            return "неполные свечи" if signals is None else "данные или время"
        fresh = session.provider.catalogue.get(symbol)
        if fresh and next_symbol(
            [fresh],
            session.active_symbols,
            session.provider.closed_symbols,
            {},
            observed,
        ):
            await asyncio.to_thread(
                self.save,
                "outside",
                entry,
                symbol,
                signals,
                observed,
                prediction=prediction,
                follow=kind == "watch",
            )

            return None
        return "пара недоступна после запроса"

    async def run(self, session, provider):
        last_slot = None
        try:
            while True:
                now = self.clock()
                if 6 <= now % 60 <= 25 and now // 60 != last_slot:
                    last_slot = now // 60
                    try:
                        await self.step(session, provider)
                    except Exception as exc:
                        LOG.warning(
                            "Background search skipped (%s)", type(exc).__name__
                        )
                await asyncio.sleep(2)
        finally:
            await provider.close()


def report(root, now=None):
    now = time.time() if now is None else now
    data = Path(root) / "data"
    path = data / FILE
    if not path.is_file():
        return "Фоновый поиск ещё не запущен."
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        started = db.execute("SELECT started FROM epoch").fetchone()[0]
        rows = [
            dict(r, seconds=60, expires_at=r["entry_at"] + 240)
            for r in db.execute("SELECT * FROM trials ORDER BY entry_at")
        ]
        calls = db.execute("SELECT count(*) FROM calls").fetchone()[0]
        scans, symbols = db.execute(
            "SELECT count(*),count(DISTINCT symbol) FROM checked"
        ).fetchone()
    early = [r for r in rows if r["kind"] == "early"]
    prices = settlement_prices(data / "community-cycles.db", early, now)
    for r in early:
        _, _, r["outcome"] = evaluate_cycle(r, prices, now, max_attempts=4)
    baseline = [
        r
        for r in load_live_signals(data / "community-live.db", started)
        if r["strategy"] in LABELS
        and r["version"] == live_version(r["strategy"])
        and r["seconds"] == 60
        and r["expires_at"] == r["entry_at"] + 240
    ]
    lines = [
        f"🔎 Поиск · с {datetime.fromtimestamp(started, MSK):%d.%m %H:%M} МСК · M1 ×4",
        f"Запросов свечей с проверкой исходов · {calls}\nУспешных проверок вне потока · {scans}, пар · {symbols}",
    ]
    for title, group in [
        ("Основа · опубликовано", baseline),
        ("После раннего WIN · по тикам", early),
        (
            "Вне пятёрки · по открытиям свечей",
            [r for r in rows if r["kind"] == "outside"],
        ),
    ]:
        lines.append("\n" + title)
        for method, label in LABELS.items():
            c = Counter(r["outcome"] for r in group if r["strategy"] == method)
            n = c["WIN"] + c["LOSS"]
            wr = f"{100 * c['WIN'] / n:.1f}%" if n else "—"
            lines.append(
                f"{label} · {wr} · ✅{c['WIN']} ❌{c['LOSS']} ➖{c['DRAW']} ⏳{c['PENDING']} ❔{c['UNKNOWN']}"
            )
    lines.append(
        "\nВ фоне каждый кандидат оценён отдельно. Входы могут пересекаться. Вне потока нет проверки тиков и доставки. Не прибавлять к основе."
    )
    return "\n".join(lines)
