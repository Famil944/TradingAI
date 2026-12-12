"""Read-only frozen comparison; financial figures are a hypothetical model."""

import json
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from services.otc_public_stats import main_signals
from services.otc_quality_recovery import load_evidence
from services.otc_strategies_live import evaluate_cycle, load_live_signals

ROOT = Path(__file__).resolve().parents[1]
MSK = ZoneInfo("Europe/Moscow")
START = datetime(2026, 12, 5, tzinfo=MSK).timestamp()
NOW = min(
    time.time(), datetime.fromisoformat("2026-12-11T21:15:56.103507+03:00").timestamp()
)
groups = defaultdict(list)
codes = dict(
    bollinger_live="S1",
    bb_reentry="S2",
    break_retest="S3",
    ema_pullback="S4",
    exhaustion="S5",
)


def normalized(r, states, outcome, sources=()):
    return dict(
        symbol=r.get("raw_symbol", r["symbol"]),
        entry_at=r["entry_at"],
        direction=r["direction"],
        version=r.get("version"),
        attempts=states,
        outcome=outcome,
        sources=sources,
    )


for r in main_signals(ROOT / "data/bollinger-cycles.db") + load_live_signals(
    ROOT / "data/community-live.db"
):
    if (
        START <= r["entry_at"] < NOW
        and r["seconds"] == 60
        and round((r["expires_at"] - r["entry_at"]) / 60) == 4
    ):
        groups["main/" + codes[r["strategy"]]].append(
            normalized(r, r["attempts"], r["outcome"])
        )

files = [
    "consensus-shadow.db",
    "quality-shadow.db",
    "dmi-quality-shadow.db",
    "quality-4v5-shadow.db",
    "squeeze-chop-shadow.db",
    "consensus-refinement.db",
    "pair-selection-shadow.db",
    "selective-shadow.db",
    "false-break-shadow.db",
    "order-block-shadow.db",
]
for filename in files:
    rows, prices, _ = load_evidence(ROOT, NOW, filename)
    cache = {}
    for r in rows:
        if not START <= r["entry_at"] < NOW:
            continue
        key = (r["symbol"], r["entry_at"], r["direction"])
        if key not in cache:
            cache[key] = evaluate_cycle(
                dict(r, seconds=60),
                prices,
                NOW,
                ROOT / "data/market-history.db",
                max_attempts=4,
            )
        states, sources, result = cache[key]
        value = normalized(r, states, result, sources)
        prefix = filename.removesuffix(".db")
        strategy = r.get("experiment", {}).get("strategy", "")
        for arm, accepted in r.get("arms", {"base": True}).items():
            if accepted:
                groups[prefix + "/" + arm].append(value)
                if filename == "squeeze-chop-shadow.db":
                    groups[prefix + "/" + strategy + "/" + arm].append(value)
        if filename == "consensus-shadow.db":
            supporters = "+".join(sorted(r.get("supporters", [])))
            if not r.get("opponents"):
                groups["combination/" + supporters].append(value)
    print(filename, len(cache), flush=True)


def net(r):
    return sum(
        (-1 if s == "LOSS" else 0.92 if s == "WIN" else 0) * 100 * 2.5**i
        for i, s in enumerate(r["attempts"][:4])
    )


def stats(rows):
    c = Counter(r["outcome"] for r in rows)
    first = Counter(r["attempts"][0] for r in rows if r["attempts"])
    known = c["WIN"] + c["LOSS"]
    first_known = first["WIN"] + first["LOSS"]
    finished = [r for r in rows if r["outcome"] in ("WIN", "LOSS", "DRAW")]
    return dict(
        total=len(rows),
        outcomes=dict(c),
        known=known,
        wr=round(100 * c["WIN"] / known, 2) if known else None,
        first=dict(first),
        first_wr=round(100 * first["WIN"] / first_known, 2) if first_known else None,
        stages=dict(Counter(len(r["attempts"]) for r in rows if r["outcome"] == "WIN")),
        net=round(sum(net(r) for r in finished), 2),
        unresolved_known_loss=round(
            sum(net(r) for r in rows if r["outcome"] not in ("WIN", "LOSS", "DRAW")), 2
        ),
    )


output = dict(
    since=datetime.fromtimestamp(START, MSK).isoformat(),
    cutoff=datetime.fromtimestamp(NOW, MSK).isoformat(),
    assumptions=dict(
        attempts=4,
        multiplier=2.5,
        first_stake=100,
        payout=0.92,
        december11_partial=True,
        hypothetical=True,
    ),
    models={},
)
for name, rows in groups.items():
    unique = {}
    for r in rows:
        unique.setdefault((r["symbol"], r["entry_at"], r["direction"]), r)
    rows = sorted(
        unique.values(), key=lambda r: (r["entry_at"], r["symbol"], r["direction"])
    )
    daily = defaultdict(list)
    for r in rows:
        daily[datetime.fromtimestamp(r["entry_at"], MSK).strftime("%Y-%m-%d")].append(r)
    split = datetime(2026, 12, 9, tzinfo=MSK).timestamp()
    output["models"][name] = dict(
        summary=stats(rows),
        daily={d: stats(v) for d, v in daily.items()},
        early=stats([r for r in rows if r["entry_at"] < split]),
        late=stats([r for r in rows if r["entry_at"] >= split]),
        records=rows,
    )
folder = ROOT / "logs" / "candidate-review"
folder.mkdir(exist_ok=True)
target = folder / (datetime.fromtimestamp(NOW, MSK).strftime("%Y%m%d-%H%M%S") + ".json")
with target.open("x", encoding="utf-8") as destination:
    json.dump(output, destination, ensure_ascii=False)
print("SAVED", target)
for name, value in sorted(
    output["models"].items(), key=lambda item: item[1]["summary"]["net"], reverse=True
):
    s = value["summary"]
    if s["known"] >= 50:
        print(
            name,
            json.dumps(s),
            "EARLY",
            value["early"]["net"],
            "LATE",
            value["late"]["net"],
            "DAILY",
            [(d[-2:], v["net"]) for d, v in value["daily"].items()],
        )
