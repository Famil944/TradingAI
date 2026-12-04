from unittest.mock import patch
from services.otc_strategies_live import evaluate_cycle
from services.otc_quality_shadow import evaluate
from services.otc_five_shadow import FiveShadow, report
from services.otc_candidate_research import TickSampler
from services.otc_public_broadcast import subscriber_card
from services.otc_cycle_dashboard import cycle_summary
from services.otc_delivery_guard import claim


def row(count=4):
    return dict(symbol="A",direction="UP",entry_at=72000,expires_at=72000+60*count,
                seconds=60,cycle_seconds=60,feature_asof=71940,observed_at=71980,payout=92,
                gates={"cycle":True},experiment=dict(strategy="S1",cycle_seconds=60,attempts=count),
                arms=dict(base=True,dmi=True,dmi_m5=True))


def test_old_three_and_new_four_remain_distinct():
    prices={("A",72000+i*60):v for i,v in enumerate([100,99,98,97,101,102])}
    assert evaluate_cycle(row(3),prices,72500)[2]=="LOSS"
    assert evaluate_cycle(row(4),prices,72239)[2]=="PENDING"
    assert evaluate_cycle(row(4),prices,72500)[0]==["LOSS"]*3+["WIN"]
    del prices[("A",72240)]
    assert evaluate_cycle(row(4),prices,72500)[2]=="UNKNOWN"


def test_four_loss_fifth_win_and_early_stops():
    p={("A",72000+i*60):v for i,v in enumerate([100,99,98,97,96,101])}
    assert evaluate(row(5),p,72600,4)==(["LOSS"]*4,"LOSS")
    assert evaluate(row(5),p,72600,5)==(["LOSS"]*4+["WIN"],"WIN")
    p[("A",72060)]=100
    assert evaluate(row(5),p,72600,5)==(["DRAW"],"DRAW")


def test_five_shadow_is_prospective_and_restores_all_targets(tmp_path):
    engine=FiveShadow(tmp_path,clock=lambda:71980)
    with patch("services.otc_five_shadow.dmi_candidates",return_value=[row(4)]):
        rows=engine.candidate_rows(({}, {}, {}, None),71980)
    assert rows[0]["expires_at"]==72300
    assert len(engine.journal.record(rows))==1
    restarted=FiveShadow(tmp_path,clock=lambda:71981)
    assert {72000+i*60 for i in range(6)}<=restarted.sampler.targets["A"]
    assert not (tmp_path/"data"/"quality-shadow.db").exists()
    text=report(tmp_path,now=72600)
    assert "×4:" in text and "×5:" in text and "×3:" not in text
    assert len(text)<4096


def test_fourth_attempt_is_visible_and_counted():
    r=dict(row(4),origin="main",strategy="bollinger_live",outcome="WIN",attempts=["LOSS"]*3+["WIN"])
    assert "4✅" in subscriber_card(r)
    assert cycle_summary([r])["stages"]==[0,0,0,1]
    sampler=TickSampler();sampler.register([row(4)],71980)
    assert {72000+i*60 for i in range(5)}<=sampler.targets["A"]


def test_four_attempt_claim_respects_old_three_attempt_lock(tmp_path):
    path=tmp_path/"claims.db"
    assert claim(path,row(3),"S1",71980,exclusive_timeframe=True)
    r=row(4);r.update(entry_at=72120,expires_at=72360)
    assert not claim(path,r,"S1",72100,exclusive_timeframe=True)
    r.update(entry_at=72180,expires_at=72420)
    assert claim(path,r,"S1",72160,exclusive_timeframe=True)
