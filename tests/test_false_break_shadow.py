from types import SimpleNamespace
from unittest.mock import patch

from services.otc_false_break_shadow import decision, candidates, FalseBreakShadow, model_net, report
from services.otc_strategy import Candle


def bars():
    result = [Candle(i*60, 100, 101, 99, 100) for i in range(60)]
    result[-1] = Candle(3540, 100, 102, 99.5, 100.5)
    return result


def snapshot():
    return ({"A": bars()}, {"A": SimpleNamespace(open=True, payout=92, observed_at=3640, name="A")},
            {"A": 3640}, None)


def test_prior_channel_and_future_bars():
    b = bars()
    d = decision(b, 3600)
    assert d["direction"] == "DOWN" and d["upper"] == 101
    b.append(Candle(3600, 100, 900, 1, 200))
    assert decision(b, 3600) == d
    b = bars(); b[-1] = Candle(3540, 100, 100.5, 98, 99.5)
    assert decision(b, 3600)["direction"] == "UP"


def test_touch_outside_double_sweep_gaps_rejected():
    for last in [Candle(3540, 100, 101, 99.5, 100),
                 Candle(3540, 100, 102, 99.5, 101),
                 Candle(3540, 100, 102, 98, 100),
                 Candle(3540, 100, 102, 99.5, 101.5)]:
        b = bars(); b[-1] = last
        assert decision(b, 3600) is None
    b = bars(); del b[-3]
    assert decision(b, 3600) is None


def test_freshness_window_restart_and_no_duplicates(tmp_path):
    snap = snapshot()
    rows = candidates(snap, 3640)
    assert len(rows) == 1 and rows[0]["entry_at"] == 3660
    assert rows[0]["expires_at"] == 3900
    assert candidates(snap, 3650) == []
    snap[2]["A"] = 3600
    assert candidates(snap, 3640) == []
    engine = FalseBreakShadow(tmp_path, clock=lambda: 3640)
    assert engine.journal.record(rows) == rows
    assert engine.journal.record(rows) == []
    restarted = FalseBreakShadow(tmp_path, clock=lambda: 3641)
    assert {3660+i*60 for i in range(5)} <= restarted.sampler.targets["A"]
    assert not (tmp_path / 'data/community-live.db').exists()


def test_stakes_and_unknown_not_counted_as_loss(tmp_path):
    assert model_net(['LOSS']*4) == -2537.5
    assert model_net(['LOSS']*3+['WIN']) == 462.5
    assert model_net(['LOSS','DRAW']) == -100
    assert model_net(['WIN','LOSS']) == 92
    assert model_net(['LOSS','UNKNOWN']) == -100
    r = candidates(snapshot(), 3640)[0]
    with patch('services.otc_false_break_shadow.load_evidence', return_value=([r], {}, set())), \
         patch('services.otc_false_break_shadow.evaluate_cycle', return_value=(['LOSS','UNKNOWN'], [], 'UNKNOWN')):
        text = report(tmp_path, now=5000)
    assert '❌0' in text and '? 1' in text and '-100.00' in text
    assert 'завершённых циклов: +0.00' in text
