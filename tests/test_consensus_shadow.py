from types import SimpleNamespace
from unittest.mock import patch
from services.otc_consensus_shadow import candidates, ConsensusShadow, report
from services.otc_strategy import Candle


def snapshot():
    bars=[Candle(i*60,100,101,99,100) for i in range(150)]
    return ({"A":bars},{"A":SimpleNamespace(name="A",open=True,payout=92,observed_at=9040)},{"A":9040},None)


def make(decisions,snap=None,now=9040):
    with patch("services.otc_consensus_shadow.signals",return_value=decisions),patch("services.otc_consensus_shadow.pattern_directions",return_value={}):
        return candidates(snapshot() if snap is None else snap,now)


def test_any_opponent_blocks_even_a_majority():
    rows=make({"bb_reentry":{"direction":"UP"},"break_retest":{"direction":"DOWN"},"ema_pullback":{"direction":"UP"}})
    assert len(rows)==3
    assert all(r["arms"]==dict(base=True,no_conflict=False,agreement=False) for r in rows)
    s2=next(r for r in rows if r["experiment"]["strategy"]=="S2")
    assert s2["supporters"]==["S2","S4"] and s2["opponents"]==["S3"]


def test_silence_is_not_a_confirming_vote():
    row=make({"bb_reentry":{"direction":"UP"}})[0]
    assert row["arms"]==dict(base=True,no_conflict=True,agreement=False)
    assert row["votes"]["S1"] is None
    rows=make({"bb_reentry":{"direction":"UP"},"exhaustion":{"direction":"UP"}})
    assert all(r["arms"]["agreement"] for r in rows)


def test_votes_are_same_pair_and_closed_at_decision():
    snap=snapshot();snap[0]["A"].append(Candle(9000,500,501,499,500))
    other=[Candle(i*60,200,201,199,200) for i in range(150)]
    snap[0]["B"]=other;snap[1]["B"]=SimpleNamespace(name="B",open=True,payout=92,observed_at=9040);snap[2]["B"]=9040
    def vote(bars,seconds,asof):
        assert seconds==60 and asof==9000 and all(b.time+60<=asof for b in bars)
        return {"bb_reentry":{"direction":"UP"}} if bars[-1].close==100 else {"break_retest":{"direction":"DOWN"}}
    with patch("services.otc_consensus_shadow.signals",side_effect=vote),patch("services.otc_consensus_shadow.pattern_directions",return_value={}):
        rows=candidates(snap,9040)
    assert len(rows)==2 and all(r["arms"]["no_conflict"] for r in rows)
    assert make({},snap,9050)==[]
    snap[2]["A"]=9000;snap[2]["B"]=9000
    assert make({"bb_reentry":{"direction":"UP"}},snap)==[]


def test_rejected_candidates_remain_as_controls_and_restart_targets(tmp_path):
    rows=make({"bb_reentry":{"direction":"UP"},"break_retest":{"direction":"DOWN"}})
    engine=ConsensusShadow(tmp_path,clock=lambda:9040)
    assert len(engine.journal.record(rows))==2
    assert engine.journal.record(rows)==[]
    restarted=ConsensusShadow(tmp_path,clock=lambda:9041)
    assert {9060+i*60 for i in range(6)}<=restarted.sampler.targets["A"]
    assert not (tmp_path/"data"/"community-live.db").exists()
    text=report(tmp_path,now=10000)
    assert "отобрано 2/2" in text and "отобрано 0/2" in text
    assert "×4" in text and "×5" in text and len(text)<4096
