import json
from types import SimpleNamespace

from services.otc_lab import Lab
from services.otc_risk_lab import (
    TickBuffer,
    assess,
    daily_model,
    dynamics,
    fit,
    paired,
    pressure,
    report,
)
from services.otc_strategies_live import LiveStrategyPublisher
from services.otc_strategy import Candle
from tests.test_selected_portfolio import candidate


def test_pressure_is_frozen_fresh_and_directional():
    stream = TickBuffer()
    for t in range(960, 1001):
        stream.add(SimpleNamespace(symbol="X", time=t, price=2000 - t), t)
    saved = stream.freeze("X")
    stream.add(SimpleNamespace(symbol="X", time=1001, price=4000), 1001)
    assert pressure(saved, 1000, "UP")["flagged"]
    assert not pressure(saved, 1000, "DOWN")["flagged"]
    assert pressure(saved, 1000, "UP") == pressure(stream.freeze("X"), 1000, "UP")
    assert pressure(saved, 1000, "UP", 980) is None
    assert pressure(saved[:10] + saved[16:], 1000, "UP") is None
    assert pressure(saved[:-4], 1000, "UP") is None
    assert pressure(saved[:-1] + ((1000, 1001, 100),), 1000, "UP")["n"] == 40


def test_dynamics_requires_complete_closes_and_combination():
    bars = [Candle(t * 60, 1000 - t, 1001 - t, 999 - t, 1000 - t) for t in range(61)]
    assert dynamics(bars, 3660, "UP")["impulse"]
    assert not dynamics(bars, 3660, "DOWN")["impulse"]
    assert dynamics(bars[1:], 3660, "UP") is None
    assert dynamics(bars + [Candle(3660, 1, 2, 1, 1)], 3660, "UP") == dynamics(
        bars, 3660, "UP"
    )
    ticks = tuple((t, t, 5000 - t) for t in range(3660, 3701))
    row = assess(dict(observed=3700, trend=False), 3720, "UP", bars, ticks, {})
    assert row["flags"]["combined"] and row["flags"]["ml"] is None
    assert (
        assess(dict(observed=3700, trend=False), 3720, "UP", bars, [], {})["flags"][
            "pressure"
        ]
        is None
    )


def test_model_training_gate_and_monotonic_score():
    from services.otc_risk_lab import probability, standardized

    samples = [([i % 10], int(i % 10 == 9)) for i in range(400)]
    assert "weights" not in fit(samples[:200])
    assert "weights" not in fit([([1], 0)] * 400)
    model = fit(samples)
    assert probability(standardized([9], model), model["weights"]) > model["threshold"]


def test_paired_uses_only_previous_resolved_and_deduplicates(tmp_path):
    pub = LiveStrategyPublisher(tmp_path, clock=lambda: 1001)
    lab = Lab(tmp_path, 990)
    data = dict(
        asof=960,
        observed=1000,
        body=0.2,
        wick=0.1,
        volatility_pct=0.1,
        dmi=dict(adx=15, plus=20, minus=15),
    )
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(lab.path)) as db, db:
        for i, m in enumerate(["bb_reentry", "exhaustion"]):
            ident = pub.journal.reserve(candidate(m), 1000)
            pub.journal.sent(ident, 1001, i + 1)
            pub.journal.save_outcome(ident, ["LOSS"] * 4, [], "LOSS", 1500)
            db.execute(
                "insert into observations values(?,?)", (ident, json.dumps(data))
            )
    assert not paired(tmp_path, 990, 1499, True)
    assert len(paired(tmp_path, 990, 1501, True)) == 1
    assert daily_model(lab.path, 990) == daily_model(lab.path, 1800)
    assert "1 уникальных" in report(tmp_path, 1800)
    assert "замеров 0/1" in report(tmp_path, 1800)


def test_frozen_observation_in_report(tmp_path):
    pub = LiveStrategyPublisher(tmp_path, clock=lambda: 1001)
    lab = Lab(tmp_path, 990)
    ident = pub.journal.reserve(candidate(), 1000)
    pub.journal.sent(ident, 1001, 1)
    pub.journal.save_outcome(ident, ["LOSS"] * 4, [], "LOSS", 1262)
    ticks = tuple((t, t, 2000 - t) for t in range(960, 1001))
    lab.record(ident, 1020, "UP", [], 1000, 1000, 910, ticks)
    Lab(tmp_path, 1400)
    text = report(tmp_path, 1500)
    assert "Давление тиков · замеров 1/1" in text
    assert "Пропустили бы ✅0 ❌1" in text
    assert "-2537.50" in text and len(text) < 4096
