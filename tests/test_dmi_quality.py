import asyncio
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock
from services.otc_strategy import Candle
from services.otc_dmi_shadow import dmi_features, rejection, DMIShadow, candidates, report, VERSION
from services.otc_live_policy import PAUSED_METHODS
from services.otc_strategies_live import LiveStrategyPublisher


def bars(direction=1):
    return [Candle(i*60,200+direction*i,202+direction*i,198+direction*i,201+direction*i) for i in range(150)]


def test_wilder_dmi_trend_and_causality():
    data=bars()
    result=dmi_features(data,9000)
    assert abs(result["adx"]-100)<1e-10
    assert result["plus"]>0 and result["minus"]==0
    assert dmi_features(data+[Candle(9000,999,1000,998,999)],9000)==result
    assert dmi_features(data[:90],5400) is None
    assert dmi_features(data[:100]+data[101:],9000) is None
    down=dmi_features(bars(-1),9000)
    assert down["minus"]>0 and down["plus"]==0
    flat=[Candle(i*60,100,100,100,100) for i in range(150)]
    assert dmi_features(flat,9000)["adx"]==0


def test_filters_do_not_confuse_trend_strength_with_direction():
    dmi=dict(adx=30,plus=10,minus=30)
    context=dict(range_ratio=1)
    assert rejection("S3","UP",dmi,context)==["weak_or_opposing_trend"]
    assert rejection("S3","DOWN",dmi,context)==[]
    assert rejection("S1","UP",dmi,context)==["strong_trend_against_reversal"]
    assert rejection("S1","UP",dict(dmi,adx=20),context)==[]
    assert rejection("S5","UP",None,context)==["missing_closed_features"]


def test_new_experiment_is_isolated_and_keeps_rejected_controls(tmp_path):
    row=dict(symbol="A",direction="UP",entry_at=9060,expires_at=9300,
        observed_at=9040,feature_asof=9000,cycle_seconds=60,payout=92,
        gates={"cycle":True},experiment=dict(strategy="S3",attempts=4),
        features=dict(range_ratio=1,**{"300":dict(trend=-1)}))
    snapshot=({"A":bars()}, {}, {}, None)
    with patch("services.otc_dmi_shadow.paired_candidates",return_value=[row]):
        rows=candidates(snapshot,9040)
    assert rows[0]["version"]==VERSION+":S3"
    assert rows[0]["arms"]==dict(base=True,dmi=True,dmi_m5=False)
    engine=DMIShadow(tmp_path,clock=lambda:9040)
    assert len(engine.journal.record(rows))==1
    assert engine.journal.record(rows)==[]
    restarted=DMIShadow(tmp_path,clock=lambda:9041)
    assert 9300 in restarted.sampler.targets["A"]
    assert not (tmp_path/"data"/"quality-shadow.db").exists()
    assert len(report(tmp_path,now=9400))<4096


def test_paused_methods_never_reserve_or_send(tmp_path):
    engine=LiveStrategyPublisher(tmp_path,clock=lambda:1000,paused_methods={"bb_reentry","break_retest","ema_pullback","exhaustion"})
    bot=SimpleNamespace(send_message=AsyncMock())
    rows=[dict(experiment=dict(method=s)) for s in engine.paused_methods]
    with patch("services.otc_strategies_live.candidate_list",return_value=rows), patch.object(engine.journal,"reserve") as reserve:
        asyncio.run(engine.publish(bot,1))
        reserve.assert_not_called()
    bot.send_message.assert_not_called()
