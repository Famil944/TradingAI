from unittest.mock import patch

from services.otc_selective_shadow import SelectiveShadow, cooldowns, report


def row(strategy="S5", supporters=None, opponents=None):
    supporters = supporters or ["S1", "S5"]
    opponents = opponents or []
    return dict(symbol="A", direction="UP", entry_at=1020, expires_at=1260,
                observed_at=1000, version="test", cycle_seconds=60, gates={"cycle": True},
                experiment=dict(strategy=strategy), supporters=supporters, opponents=opponents,
                arms=dict(agreement=len(supporters) >= 2 and not opponents))


def test_frozen_selection_and_restart(tmp_path):
    engine = SelectiveShadow(tmp_path, clock=lambda: 1000)
    originals = [row(), row("S4", ["S4"]), row("S2", ["S2", "S5"], ["S3"])]
    with patch("services.otc_selective_shadow.candidates", return_value=originals):
        rows = engine.candidate_rows(None, 1000)
    assert rows[0]["arms"]["s5"]
    assert not rows[1]["arms"]["without_s4"]
    assert not rows[2]["arms"]["s5"]
    assert all(r["expires_at"] == 1260 and r["experiment"]["attempts"] == 4 for r in rows)
    assert len(engine.journal.record(rows)) == 3
    assert engine.journal.record(rows) == []
    restarted = SelectiveShadow(tmp_path, clock=lambda: 1001)
    assert {1020, 1080, 1140, 1200, 1260} <= restarted.sampler.targets["A"]
    assert restarted.repeat_diagnostics is None
    assert len(report(tmp_path, now=1001)) < 4096


def test_only_four_known_losses_trigger_and_expire():
    r = row(); r["arms"] = {"cooldown": True}
    prices = {("A", 1020+i*60): 100-i for i in range(5)}
    assert cooldowns([r], prices, 1259) == {}
    assert cooldowns([r], prices, 1261) == {"A": 2160}
    assert cooldowns([r], prices, 2160) == {}
    missing = dict(prices); del missing[("A", 1140)]
    assert cooldowns([r], missing, 1500) == {}
    r["arms"]["cooldown"] = False
    assert cooldowns([r], prices, 1261) == {}


def test_s4_duplicate_does_not_remove_other_method(tmp_path):
    engine = SelectiveShadow(tmp_path, clock=lambda: 1000)
    with patch("services.otc_selective_shadow.candidates", return_value=[row("S4"), row("S5")]):
        rows = engine.candidate_rows(None, 1000)
    engine.journal.record(rows)
    text = report(tmp_path, now=1001)
    assert "Контроль S1–S5 · входов 1" in text
    assert "Без самостоятельных S4 · входов 1" in text
    assert "Согласование с S5 · входов 1" in text
