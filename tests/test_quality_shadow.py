from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from services.otc_quality_shadow import (QualityShadow, context_features, candidates,
    decisions, evaluate, report, VERSION, VARIANTS)
from services.otc_strategy import Candle
from services.otc_market import ACTIVE_TIMEFRAMES


def row():
    return dict(symbol="A",direction="UP",entry_at=72000,expires_at=72240,
                cycle_seconds=60,observed_at=71980,feature_asof=71940,payout=92,
                version=VERSION+":S1",gates={"cycle":True},
                arms={k:True for k in VARIANTS},
                experiment=dict(strategy="S1",attempts=4,cycle_seconds=60))


def prices(values):
    return {("A",72000+i*60):v for i,v in enumerate(values)}


def test_fourth_attempt_rescue_is_not_a_three_attempt_win():
    r=row();p=prices([100,99,98,97,101])
    assert evaluate(r,p,72240,3) == (["LOSS"]*3,"LOSS")
    assert evaluate(r,p,72239,4) == (["LOSS"]*3,"PENDING")
    assert evaluate(r,p,72240,4) == (["LOSS"]*3+["WIN"],"WIN")
    assert evaluate(r,prices([100,99,98,97,96]),72240,4) == (["LOSS"]*4,"LOSS")


def test_draw_unknown_and_win_stop_before_fourth():
    r=row()
    assert evaluate(r,prices([100,100,99,98,101]),72500,4) == (["DRAW"],"DRAW")
    assert evaluate(r,prices([100,101,99,98,97]),72500,4) == (["WIN"],"WIN")
    missing=prices([100,99,98,97,101]);missing.pop(("A",72120))
    assert evaluate(r,missing,72500,4) == (["LOSS","UNKNOWN"],"UNKNOWN")
    assert evaluate(r,prices([100,99,98,97]),72420,4) == (["LOSS"]*3+["UNKNOWN"],"UNKNOWN")


def history():
    return [Candle(i*60,100+i*.01,100.1+i*.01,99.9+i*.01,100+i*.01) for i in range(1200)]


def test_context_uses_only_complete_closed_frames():
    bars=history();cutoff=71940
    f=context_features(bars,cutoff)
    assert f["3600"]["last_closed"] == 68400
    assert f["900"]["last_closed"] == 71100
    assert f["300"]["last_closed"] == 71700
    assert f == context_features(bars+[Candle(72000,500,600,400,550)],cutoff)
    assert context_features(bars[:100],6000)["3600"] is None
    assert context_features(bars[:-3]+bars[-2:],72000) is None


def test_fixed_filters_keep_rejection_reasons():
    f=context_features(history(),71940)
    assert "opposing_persistent_trend" in decisions("S1","DOWN",f)["regime"]
    assert decisions("S4","UP",f)["regime"] == []
    f=dict(f,range_ratio=4)
    assert "abnormal_candle_range" in decisions("S4","UP",f)["volatility"]
    assert "missing_features" in decisions("S5","UP",None)["context"]


def test_paired_rows_preserve_rejected_arms_and_restart_targets(tmp_path):
    bars=history();r=row();r["experiment"]={"strategy":"S1"}
    snapshot=({"A":bars},{"A":SimpleNamespace(name="A")},{"A":71980},None)
    with patch("services.otc_quality_shadow.base_candidates",return_value=[r]):
        rows=candidates(snapshot,71980)
        assert len(rows)==1 and rows[0]["experiment"]["attempts"]==4
        assert rows[0]["arms"]["base"]
        assert len(rows[0]["arms"])==4
        assert candidates((*snapshot[:3],72250),71980)==[]
    engine=QualityShadow(tmp_path,clock=lambda:71980)
    assert len(engine.journal.record(rows))==1
    assert engine.journal.record(rows)==[]
    restarted=QualityShadow(tmp_path,clock=lambda:71981)
    assert {72000,72060,72120,72180,72240} <= restarted.sampler.targets["A"]
    assert ACTIVE_TIMEFRAMES==(60,)
    assert not (tmp_path/"data"/"community-live.db").exists()
    assert not (tmp_path/"data"/"bollinger-cycles.db").exists()


def test_report_counts_full_losses_and_equal_stake_pnl(tmp_path):
    engine=QualityShadow(tmp_path,clock=lambda:71980)
    engine.journal.record([row()])
    engine.journal.candidates.samples([("A",t,t,t,p) for (_,t),p in prices([100,99,98,97,101]).items()])
    text=report(tmp_path,now=72500)
    assert "×3: WR 0.0% · ✅0 ❌1" in text
    assert "×4: WR 100.0% · ✅1 ❌0" in text
    assert "4: 1" in text
    assert "-2.08 ед." in text
    assert "отобрано 0/0" in report(tmp_path,now=72500,segment="nearhour")
    assert len(text)<4096


def test_history_recovery_is_audited_and_preserves_ticks(tmp_path):
    import sqlite3
    from services.otc_quality_recovery import recover_history, load_evidence
    engine=QualityShadow(tmp_path,clock=lambda:71980)
    engine.journal.record([row()])
    engine.journal.candidates.samples([("A",72000,72000,72000,100)])
    with sqlite3.connect(tmp_path/"data"/"market-history.db") as db:
        db.execute("CREATE TABLE bars(symbol,time,open,first_observed,last_observed,source,revisions)")
        db.executemany("INSERT INTO bars VALUES(?,?,?,?,?,?,?)",[
            ("A",72000,999,72400,72400,"otcharts_history",0),
            ("A",72060,99,72400,72400,"otcharts_history",0),
            ("A",72120,98,72400,72400,"otcharts_history",1),
            ("A",72180,97,72400,72400,"tick",0),
            ("A",72240,101,72400,72400,"otcharts_history",0)])
    result=recover_history(tmp_path,72500)
    assert result["results"][0][-1]=="UNKNOWN"
    _,p,recovered=load_evidence(tmp_path,72500)
    assert p[("A",72000)]==100
    assert ("A",72120) not in p and ("A",72180) not in p
    assert recovered=={("A",72060),("A",72240)}
    with sqlite3.connect(tmp_path/"data"/"market-history.db") as db:
        db.execute("UPDATE bars SET revisions=0,source='otcharts_history'")
    result=recover_history(tmp_path,72501)
    assert result["results"][0][-2:]==("LOSS","WIN")
    assert recover_history(tmp_path,72502)["points_saved"]==0
    with sqlite3.connect(tmp_path/"data"/"quality-shadow.db") as db:
        assert db.execute("SELECT COUNT(*) FROM samples").fetchone()[0]==1
    text=report(tmp_path,now=72502)
    assert "Из них расчёт по историческим ценам: 1" in text
    assert len(text)<4096
    assert load_evidence(tmp_path,72499)[2]==set()
