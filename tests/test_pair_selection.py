import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from services.otc_consensus_research import single_entry_report
from services.otc_pair_selection import (
    PairJournal,
    PairSelectionShadow,
    candidates,
    report,
)
from services.otc_strategy import Candle
from tests.test_consensus_shadow import snapshot


def pool_snapshot():
    snap = snapshot()
    for symbol in ("B", "C"):
        snap[0][symbol] = list(snap[0]["A"])
        snap[1][symbol] = SimpleNamespace(
            name=symbol, open=True, payout=92, observed_at=9040
        )
        snap[2][symbol] = 9040
    snap[0]["B"][-1] = Candle(8940, 99.5, 101, 99, 100.8)
    return snap


def pool(snap=None):
    with (
        patch(
            "services.otc_pair_selection.votes_for",
            return_value=({}, dict(S1="UP", S5="UP")),
        ),
        patch(
            "services.otc_pair_selection.symbol_priority", side_effect=lambda s: ord(s)
        ),
    ):
        return candidates(pool_snapshot() if snap is None else snap, 9040)


def test_quality_can_choose_different_pair_and_keeps_unselected():
    rows = pool()
    assert len(rows) == 3
    assert next(r["symbol"] for r in rows if r["arms"]["priority"]) == "A"
    assert next(r["symbol"] for r in rows if r["arms"]["geometry"]) == "B"
    assert not any(rows[2]["arms"].values())
    assert rows[1]["score"] > rows[0]["score"]
    assert all(r["pool_size"] == 3 for r in rows)


def test_forming_candle_cannot_improve_quality_and_opposition_excludes_pair():
    snap = pool_snapshot()
    base = pool(snap)
    snap[0]["A"].append(Candle(9000, 100, 900, 1, 899))
    assert [(r["symbol"], r["score"]) for r in pool(snap)] == [
        (r["symbol"], r["score"]) for r in base
    ]
    with patch(
        "services.otc_pair_selection.votes_for",
        return_value=({}, dict(S1="UP", S2="UP", S3="DOWN")),
    ):
        assert candidates(snap, 9040) == []
    snap[2]["B"] = 9000
    assert len(pool(snap)) == 2


def test_atomic_pool_common_slot_and_restart_targets(tmp_path):
    engine = PairSelectionShadow(tmp_path, clock=lambda: 9040)
    rows = pool()
    assert len(engine.journal.record(rows)) == 3
    assert engine.journal.record(rows) == []
    overlap = [dict(r, entry_at=9120, expires_at=9360) for r in rows]
    assert engine.journal.record(overlap) == []
    restart = PairSelectionShadow(tmp_path, clock=lambda: 9041)
    assert all(
        {9060, 9120, 9180, 9240, 9300} <= restart.sampler.targets[s]
        for s in ("A", "B", "C")
    )
    with sqlite3.connect(engine.journal.path) as db:
        saved = [json.loads(r[0]) for r in db.execute("SELECT payload FROM candidates")]
    assert len(saved) == 3 and any(not any(r["arms"].values()) for r in saved)
    with pytest.raises(ValueError, match="Incomplete"):
        PairJournal(tmp_path / "other.db").record(rows[:2])
    assert len(report(tmp_path, now=10000)) < 4096


def test_entire_window_rejected_if_one_candidate_stales_before_record(tmp_path):
    engine = PairSelectionShadow(tmp_path, clock=lambda: 9040)
    engine.snapshot = pool_snapshot()
    session = SimpleNamespace(running=lambda: True, transport="live")
    with (
        patch("services.otc_pair_selection.candidates", return_value=pool()),
        patch(
            "services.otc_pair_selection.check_data",
            side_effect=lambda r, *args: "stale" if r["symbol"] == "C" else None,
        ),
    ):
        asyncio.run(engine.tick(session, SimpleNamespace(enabled=True)))
    with sqlite3.connect(engine.journal.path) as db:
        assert db.execute("SELECT count(*) FROM candidates").fetchone()[0] == 0


def test_single_entry_counts_loss_even_if_later_cycle_would_win(tmp_path):
    r = dict(pool()[0], arms={"agreement": True}, experiment={"strategy": "S1"})
    with (
        patch(
            "services.otc_consensus_research.load_evidence",
            return_value=([r, r], {}, set()),
        ),
        patch(
            "services.otc_consensus_research.evaluate_cycle",
            return_value=(["LOSS"], [], "LOSS"),
        ) as evaluate,
    ):
        text = single_entry_report(tmp_path, now=10000)
    assert evaluate.call_args.kwargs["max_attempts"] == 1
    assert "✅0 ❌1" in text and "-100 ₽" in text


def test_paired_report_keeps_losing_quality_choice(tmp_path):
    rows = pool()

    def outcomes(row, *args, **kwargs):
        return (
            (["WIN"], [], "WIN") if row["symbol"] == "A" else (["LOSS"] * 4, [], "LOSS")
        )

    with (
        patch(
            "services.otc_pair_selection.load_evidence", return_value=(rows, {}, set())
        ),
        patch("services.otc_pair_selection.evaluate_cycle", side_effect=outcomes),
    ):
        text = report(tmp_path, now=10000)
    assert "Разный выбор: 1 окон" in text
    assert "На 1 общих завершённых окнах разница ×4: -1592 ₽" in text
