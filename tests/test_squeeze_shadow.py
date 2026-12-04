import math
from types import SimpleNamespace
from unittest.mock import patch
from services.otc_strategy import Candle
from services.otc_squeeze_shadow import closed_bars, decision, chop_value, chop_allowed, candidates, SqueezeShadow, report
from services.otc_five_shadow import report as five_report
from services.otc_five_shadow import VERSION as FIVE_VERSION
from services.otc_quality_shadow import QualityShadow


def bars(jump=3):
    data=[Candle(i*60,100,100.1,99.9,100) for i in range(149)]
    data.append(Candle(8940,100,max(100,100+jump)+.1,min(100,100+jump)-.1,100+jump))
    return data


def test_squeeze_release_requires_momentum_and_only_closed_data():
    for jump,direction in ((3,"UP"),(-3,"DOWN")):
        data=bars(jump)
        assert decision(data)["direction"]==direction
        assert decision(data[:-1]) is None
        assert closed_bars(data+[Candle(9000,999,999,999,999)],9000)==data
        assert closed_bars(data[:80]+data[81:],9000) is None
        continuation=data+[Candle(9000,100+jump,104,96,100+jump)]
        assert decision(continuation) is None
    assert closed_bars(bars()[:99],5940) is None


def test_chop_formula_flat_degenerate_and_fixed_regimes():
    flat=bars(0)
    assert math.isclose(chop_value(flat),100,abs_tol=1e-8)
    assert chop_value([Candle(i*60,100,100,100,100) for i in range(100)]) is None
    assert chop_allowed("S1",70) and not chop_allowed("S3",70)
    assert chop_allowed("S3",30) and chop_allowed("SQ",30)
    assert not chop_allowed("S1",30) and not chop_allowed("SQ",None)


def test_squeeze_is_separate_prospective_five_attempt_journal(tmp_path):
    now=9040
    data=bars()
    snapshot=({"A":data},{"A":SimpleNamespace(name="A",open=True,payout=92,observed_at=now)},{"A":now},None)
    with patch("services.otc_squeeze_shadow.original_candidates",return_value=[]):
        rows=candidates(snapshot,now)
        assert candidates(snapshot,9050)==[]
    assert len(rows)==1 and rows[0]["experiment"]["strategy"]=="SQ"
    assert rows[0]["feature_asof"]==9000 and rows[0]["entry_at"]==9060
    assert rows[0]["expires_at"]==9360
    engine=SqueezeShadow(tmp_path,clock=lambda:now)
    assert len(engine.journal.record(rows))==1
    assert engine.journal.record(rows)==[]
    restarted=SqueezeShadow(tmp_path,clock=lambda:9041)
    assert {9060+i*60 for i in range(6)}<=restarted.sampler.targets["A"]
    assert not (tmp_path/"data"/"community-live.db").exists()
    text=report(tmp_path,now=10000)
    assert "SQ" in text and "×4" in text and "×5" in text
    assert len(text)<4096


def test_paired_report_does_not_claim_missing_fifth_is_improvement(tmp_path):
    class Journal(QualityShadow):
        filename="quality-4v5-shadow.db"
    engine=Journal(tmp_path,clock=lambda:1000)
    base=dict(symbol="A",direction="UP",entry_at=1020,expires_at=1320,
        observed_at=1000,cycle_seconds=60,version=FIVE_VERSION+":S1",
        gates={"cycle":True},payout=92,arms=dict(base=True),experiment=dict(strategy="S1",attempts=5))
    other=dict(base,symbol="B",version=FIVE_VERSION+":S2",experiment=dict(strategy="S2",attempts=5))
    engine.journal.record([base,other])
    samples=[]
    for symbol,values in (("A",[100,99,98,97,96]),("B",[100,101])):
        samples.extend((symbol,1020+i*60,1020+i*60,1020+i*60,p) for i,p in enumerate(values))
    engine.journal.candidates.samples(samples)
    text=five_report(tmp_path,now=2000)
    assert "×4: WR 50.0%" in text and "×5: WR 100.0%" in text
    assert "На общих 1 исходах: ×4 100.0% → ×5 100.0%" in text
    assert "Попытка 5 нужна: 1; спасла 0, проиграна 0" in text
    assert "нет цены 1" in text


def test_missing_tick_cannot_hide_a_known_four_attempt_loss(tmp_path):
    import sqlite3
    from services.otc_five_shadow import FiveShadow
    engine=FiveShadow(tmp_path,clock=lambda:1000)
    row=dict(symbol="A",direction="UP",entry_at=1020,expires_at=1320,
        observed_at=1000,cycle_seconds=60,version=FIVE_VERSION+":S1",
        gates={"cycle":True},payout=92,arms=dict(base=True),experiment=dict(strategy="S1",attempts=5))
    engine.journal.record([row])
    values=[100,99,98,97,96,101]
    engine.journal.candidates.samples([("A",1020+i*60,1020+i*60,1020+i*60,p)
        for i,p in enumerate(values) if i!=2])
    assert "❔1" in five_report(tmp_path,now=2000)
    with sqlite3.connect(tmp_path/"data"/"market-history.db") as db:
        db.execute("CREATE TABLE bars(symbol,time,open,source,revisions)")
        db.executemany("INSERT INTO bars VALUES(?,?,?,'otcharts_history',0)",
                       [("A",1020+i*60,p) for i,p in enumerate(values)])
    text=five_report(tmp_path,now=2000)
    assert "×4: WR 0.0% · ✅0 ❌1" in text
    assert "×5: WR 100.0% · ✅1 ❌0" in text
    assert "Из них расчёт по историческим ценам: 1" in text
    assert "Попытка 5 нужна: 1; спасла 1" in text
    with sqlite3.connect(tmp_path/"data"/"quality-4v5-shadow.db") as db:
        assert db.execute("SELECT COUNT(*) FROM samples").fetchone()[0]==5
    with sqlite3.connect(tmp_path/"data"/"market-history.db") as db:
        db.execute("UPDATE bars SET revisions=1 WHERE time=1140")
    assert "❔1" in five_report(tmp_path,now=2000)
