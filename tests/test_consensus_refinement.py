from types import SimpleNamespace
from unittest.mock import patch

from services.otc_consensus_refinement import (
    ConsensusRefinement,
    money,
    refine,
    report,
    validation_report,
)
from services.otc_consensus_shadow import ConsensusShadow
from tests.test_consensus_shadow import make, snapshot


def row(supporters, price=100.5):
    r = make({"bb_reentry": {"direction": "UP"}, "exhaustion": {"direction": "UP"}})[0]
    r["supporters"] = supporters
    r["entry_lag"].update(decision_price=price, scale=2, tick_at=9040)
    return r


def test_family_and_distance_arms_are_independent():
    r = refine(row(["S1", "S2"]))
    assert r["arms"] == dict(
        base=True, families=False, not_extended=True, combined=False
    )
    r = refine(row(["S1", "S5"], 102))
    assert r["arms"] == dict(
        base=True, families=True, not_extended=False, combined=False
    )
    r = refine(row(["S1", "S5"], 101))
    assert all(r["arms"].values())
    r = refine(row(["S1", "S5"], None))
    assert r["arms"]["families"] and not r["arms"]["not_extended"]


def test_direction_and_stale_price():
    r = row(["S1", "S5"], 98)
    r["direction"] = "DOWN"
    assert not refine(r)["arms"]["not_extended"]
    r["entry_lag"]["tick_at"] = 9000
    assert refine(r)["refinement"]["decision_distance"] is None
    r["entry_lag"]["tick_at"] = 9041
    assert refine(r)["refinement"]["decision_distance"] is None


def test_decision_price_comes_from_live_tick_not_closed_candle(tmp_path):
    engine = ConsensusShadow(tmp_path, clock=lambda: 9040)
    decisions = {"bb_reentry": {"direction": "UP"}, "exhaustion": {"direction": "UP"}}
    with (
        patch("services.otc_consensus_shadow.signals", return_value=decisions),
        patch("services.otc_consensus_shadow.pattern_directions", return_value={}),
    ):
        assert (
            engine.candidate_rows(snapshot(), 9040)[0]["entry_lag"]["decision_price"]
            is None
        )
        engine.observe_tick(SimpleNamespace(symbol="A", price=103, time=9039), 9040)
        r = engine.candidate_rows(snapshot(), 9040)[0]
        assert r["entry_lag"]["decision_price"] == 103
        assert r["entry_lag"]["reference_close"] == 100


def test_controls_preserved_report_and_validation(tmp_path):
    engine = ConsensusRefinement(tmp_path, clock=lambda: 9040)
    rows = [refine(row(["S1", "S2"], 102)), refine(row(["S1", "S5"], 100))]
    # Distinct minutes so independent controls are persisted.
    rows[1] = dict(rows[1], entry_at=9420, expires_at=9720, observed_at=9400)
    assert len(engine.journal.record(rows)) == 2
    text = report(tmp_path, now=10000)
    assert "×3" in text and "×4" in text and "×5" in text
    assert "Согласны ≥2 · контроль: 2/2" in text
    assert "Оба условия: 1/2" in text and len(text) < 4096
    assert "контроль: 0/0" in validation_report(tmp_path, now=10000)
    assert not (tmp_path / "data/community-live.db").exists()
    restart = ConsensusRefinement(tmp_path, clock=lambda: 9041)
    assert 9360 in restart.sampler.targets["A"]


def test_money_includes_losses_before_unknown_draw_and_fifth():
    assert money(["LOSS", "DRAW"], 92, 4) == (-100, 0)
    assert money(["LOSS", "UNKNOWN"], 92, 4) == (-100, 250)
    assert money(["LOSS"] * 4 + ["WIN"], 92, 5) == (1056.25, 0)
    assert money(["LOSS"] * 4, 92, 4) == (-2537.5, 0)


def test_main_menu_hides_retired_experiments_but_archive_keeps_them():
    from bot import otc_commands as ui

    service = SimpleNamespace(config=SimpleNamespace(cycles_only=True))
    with patch.object(ui, "service", service):
        buttons = [b for row in ui.menu(1).inline_keyboard for b in row]
        actions = {b.callback_data for b in buttons}
        assert "otc:refinement:all:all" not in actions
        assert not any(
            "squeezequality" in a or "rsishadow" in a or "fivequality" in a
            for a in actions
        )
        expanded = {
            b.callback_data
            for row in ui.menu(1, expanded=True).inline_keyboard
            for b in row
        }
        assert "otc:researcharchive" in expanded
    archive = {b.callback_data for row in ui.archive_rows() for b in row}
    assert "otc:squeezequality:all:all" in archive


def test_stopped_experiment_keeps_sampler_but_never_creates_candidates(tmp_path):
    engine = ConsensusRefinement(tmp_path, clock=lambda: 9040)
    candidate = refine(row(["S1", "S5"]))
    engine.journal.record([candidate])
    stopped = ConsensusRefinement(tmp_path, clock=lambda: 9041, collect=False)
    assert stopped.candidate_rows(snapshot(), 9041) == []
    assert 9360 in stopped.sampler.targets["A"]
    assert "сбор остановлен" in report(tmp_path, now=9041)
