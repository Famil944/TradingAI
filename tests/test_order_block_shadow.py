from unittest.mock import patch
from services.otc_order_block_shadow import decision, OrderBlockShadow, report, model_net
from services.otc_strategy import Candle


def bars():
    b = [Candle(i*60,100,101,99,100) for i in range(60)]
    b[-3] = Candle(3420,100.5,101,99,100)
    b[-2] = Candle(3480,100,104,100,104)
    b[-1] = Candle(3540,100.5,103,100,102)
    return b


def test_confirm_then_first_return_both_directions():
    b = bars(); d = decision(b,3600)
    assert d['direction']=='UP' and d['confirmed_at']==3540 and d['retest_at']==3600
    assert d['lower']==99 and d['upper']==101
    mirrored=[Candle(x.time,200-x.open,200-x.low,200-x.high,200-x.close) for x in b]
    assert decision(mirrored,3600)['direction']=='DOWN'


def test_no_future_or_immediate_impulse_entry():
    b=bars()
    assert decision(b,3540) is None
    d=decision(b,3600)
    b.append(Candle(3600,102,200,1,190))
    assert decision(b,3600)==d


def test_second_touch_gap_and_failed_bounce_rejected():
    b=bars(); b.append(Candle(3600,100.5,103,100,102))
    assert decision(b,3660) is None
    b=bars(); b[-1]=Candle(3540,103,103,98,98)
    assert decision(b,3600) is None
    b=bars(); del b[-5]
    assert decision(b,3600) is None


def test_persistent_24_hour_window_and_report(tmp_path):
    engine=OrderBlockShadow(tmp_path,clock=lambda:1000)
    assert engine.ends_at==87400
    restarted=OrderBlockShadow(tmp_path,clock=lambda:2000)
    assert restarted.ends_at==87400
    with patch('services.otc_order_block_shadow.candidates',return_value=['candidate']) as fn:
        assert restarted.candidate_rows(None,87399)==['candidate']
        assert restarted.candidate_rows(None,87400)==[]
        assert fn.call_count==1
    assert 'Ордер-блок' in report(tmp_path,now=2000)
    assert model_net(['LOSS']*4)==-2537.5
