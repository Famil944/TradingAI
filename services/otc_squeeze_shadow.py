"""Frozen Squeeze/CHOP adaptation, prospective shadow only.

Sources:
https://chartschool.stockcharts.com/table-of-contents/technical-indicators-and-overlays/technical-indicators/ttm-squeeze
https://www.tradingview.com/support/solutions/43000501980-choppiness-index-chop/
Our explicit KC variant: SMA(close,20) +/- 1.5*Wilder ATR20.
This is an adaptation, not claimed bit-identical to a vendor's TTM implementation.
"""
import math
from statistics import mean, pstdev

from services.otc_delivery_guard import check_data
from services.otc_m1_cycles_shadow import candidates as original_candidates
from services.otc_market import symbol_priority
from services.otc_quality_shadow import QualityShadow
from services.otc_quality_shadow import report as paired_report

VERSION="squeeze-chop-m1-4v5-v1"
STRATEGIES=("S1","S2","S3","S4","S5","SQ")
VARIANTS={"base":"Без CHOP", "chop":"С фильтром CHOP"}


def closed_bars(minutes,cutoff):
    bars=[b for b in minutes if b.time+60<=cutoff][-150:]
    if len(bars)<100 or bars[-1].time+60!=cutoff:
        return None
    if any(b.time-a.time!=60 for a,b in zip(bars,bars[1:])):
        return None
    if any(not all(math.isfinite(v) and v>0 for v in (b.open,b.high,b.low,b.close))
           or not b.low<=min(b.open,b.close)<=max(b.open,b.close)<=b.high for b in bars):
        return None
    return bars


def tr(a,b):
    return max(b.high-b.low,abs(b.high-a.close),abs(b.low-a.close))


def chop_value(bars):
    window=bars[-14:]
    span=max(b.high for b in window)-min(b.low for b in window)
    total=sum(tr(a,b) for a,b in zip(bars[-15:-1],window))
    if span<=0 or total<=0:
        return None
    return 100*math.log10(total/span)/math.log10(14)


def compression(bars):
    ranges=[tr(a,b) for a,b in zip(bars,bars[1:])]
    atr=mean(ranges[:20])
    for value in ranges[20:]:
        atr=(atr*19+value)/20
    # Both bands share SMA(close,20); test strict containment.
    return 2*pstdev([b.close for b in bars[-20:]]) < 1.5*atr


def momentum(bars):
    deltas=[]
    for end in range(len(bars)-19,len(bars)+1):
        window=bars[end-20:end]
        mid=(max(b.high for b in window)+min(b.low for b in window))/2
        deltas.append(window[-1].close-(mid+mean(b.close for b in window))/2)
    center=mean(deltas)
    slope=sum((i-9.5)*(v-center) for i,v in enumerate(deltas))/665
    return center+slope*9.5


def decision(bars):
    if not compression(bars[:-1]) or compression(bars):
        return None
    previous,current=momentum(bars[:-1]),momentum(bars)
    direction="UP" if current>0 and current>previous else "DOWN" if current<0 and current<previous else None
    if direction is None:
        return None
    return dict(direction=direction,momentum=current,previous_momentum=previous,
                squeeze_before=True,squeeze_now=False,last_closed=bars[-1].time+60)


def chop_allowed(strategy,value):
    if value is None:
        return False
    return value>=61.8 if strategy in ("S1","S2","S5") else value<=38.2


def candidates(snapshot,now):
    entry=int(now)//60*60+60
    if snapshot is None or not 15<=entry-now<=20:
        return []
    history,assets,quotes,end=snapshot
    if end and entry+360>end:
        return []
    validated={s:closed_bars(b,entry-60) for s,b in history.items()}
    rows=original_candidates(snapshot,now)
    squeezes=[]
    for symbol,bars in validated.items():
        if bars is None:
            continue
        base=dict(symbol=symbol,entry_at=entry,expires_at=entry+300,
                  cycle_seconds=60,feature_asof=entry-60,observed_at=now,gates={"cycle":True})
        if check_data(base,snapshot,now):
            continue
        evidence=decision(bars)
        if evidence:
            asset=assets[symbol]
            squeezes.append(dict(base,name=asset.name or symbol,payout=asset.payout,
                direction=evidence["direction"],evidence=evidence,experiment=dict(strategy="SQ")))
    if squeezes:
        rows.append(min(squeezes,key=lambda r:(symbol_priority(r["symbol"]),-r["payout"],r["symbol"])))
    for row in rows:
        strategy=row["experiment"]["strategy"]
        bars=validated.get(row["symbol"])
        value=chop_value(bars) if bars else None
        allowed=chop_allowed(strategy,value)
        row.update(version=VERSION+":"+strategy,expires_at=entry+300,
            chop14=value,arms=dict(base=True,chop=allowed),
            filter_reasons=dict(chop=[] if allowed else ["missing_chop" if value is None else "regime_not_matched"]),
            experiment=dict(strategy=strategy,version=VERSION,cycle_seconds=60,attempts=5,shadow_only=True,paired=True))
    return rows


class SqueezeShadow(QualityShadow):
    filename="squeeze-chop-shadow.db"
    label="Squeeze + CHOP 4v5 v1"

    def candidate_rows(self,snapshot,now):
        return candidates(snapshot,now)


def report(root,strategy="SQ",now=None,*,segment="all"):
    return paired_report(root,strategy,now,segment=segment,version=VERSION,
        variants=VARIANTS,filename=SqueezeShadow.filename,limits=(4,5),strategies=STRATEGIES[:-1] if strategy=="all" else STRATEGIES,
        title="🧪 Squeeze · 4 / 5 попыток" if strategy=="SQ" else "🧪 CHOP · фильтр S1–S5 · 4 / 5 попыток")
