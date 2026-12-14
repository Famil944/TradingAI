"""Frozen DMI hypotheses on future signals; isolated journal and no delivery."""
import math

from services.otc_quality_shadow import QualityShadow
from services.otc_quality_shadow import candidates as paired_candidates
from services.otc_quality_shadow import report as paired_report

# Wilder ADX/DMI definitions and conventional 25 threshold:
# https://www.tradingview.com/support/solutions/43000502250-directional-movement-dmi/
# Fixed before prospective observation; no claim that 25 is optimal for OTC M1.
VERSION = "dmi-paired-3v4-v1"
VARIANTS = {"base": "Контроль без нового фильтра", "dmi": "ADX/DMI + диапазон", "dmi_m5": "ADX/DMI + закрытая M5"}


def dmi_features(minutes, cutoff, period=14, *, bar_seconds=60):
    bars = [b for b in minutes if b.time+bar_seconds <= cutoff][-150:]
    if len(bars)<100 or bars[-1].time+bar_seconds != cutoff:
        return None
    if any(b.time-a.time != bar_seconds for a,b in zip(bars,bars[1:])):
        return None
    if any(not all(math.isfinite(v) and v>0 for v in (b.open,b.high,b.low,b.close))
           or not b.low<=min(b.open,b.close)<=max(b.open,b.close)<=b.high for b in bars):
        return None
    triples=[]
    for a,b in zip(bars,bars[1:]):
        up,down=b.high-a.high,a.low-b.low
        triples.append((max(b.high-b.low,abs(b.high-a.close),abs(b.low-a.close)),
                        up if up>down and up>0 else 0,down if down>up and down>0 else 0))
    smooth=[sum(x[i] for x in triples[:period]) for i in range(3)]
    dx=[]
    for index in range(period-1,len(triples)):
        if index>=period:
            smooth=[v-v/period+triples[index][i] for i,v in enumerate(smooth)]
        plus=100*smooth[1]/smooth[0] if smooth[0] else 0
        minus=100*smooth[2]/smooth[0] if smooth[0] else 0
        dx.append(100*abs(plus-minus)/(plus+minus) if plus+minus else 0)
    adx=sum(dx[:period])/period
    for value in dx[period:]:
        adx=(adx*(period-1)+value)/period
    return dict(adx=adx,plus=plus,minus=minus,last_closed=cutoff)


def rejection(strategy, direction, dmi, context):
    if dmi is None or context is None:
        return ["missing_closed_features"]
    reasons=[]
    sign=1 if direction=="UP" else -1
    trend=1 if dmi["plus"]>dmi["minus"] else -1 if dmi["minus"]>dmi["plus"] else 0
    if strategy in ("S3","S4"):
        if dmi["adx"]<25 or trend!=sign:
            reasons.append("weak_or_opposing_trend")
    elif dmi["adx"]>=25 and trend==-sign:
        reasons.append("strong_trend_against_reversal")
    ratio=context["range_ratio"]
    if ratio is None or not .25<=ratio<=2.5:
        reasons.append("abnormal_range")
    return reasons


def candidates(snapshot, now):
    rows=paired_candidates(snapshot,now)
    for row in rows:
        strategy=row["experiment"]["strategy"]
        dmi=dmi_features(snapshot[0][row["symbol"]],row["feature_asof"])
        reasons=rejection(strategy,row["direction"],dmi,row["features"])
        m5=list(reasons)
        frame=(row["features"] or {}).get("300")
        sign=1 if row["direction"]=="UP" else -1
        if frame is None:
            m5.append("missing_closed_m5")
        elif frame["trend"]!=sign:
            m5.append("m5_not_aligned")
        row.update(version=VERSION+":"+strategy,dmi=dmi,
                   arms=dict(base=True,dmi=not reasons,dmi_m5=not m5),
                   filter_reasons=dict(dmi=reasons,dmi_m5=m5))
        row["experiment"]=dict(row["experiment"],version=VERSION)
    return rows


class DMIShadow(QualityShadow):
    filename="dmi-quality-shadow.db"
    label="DMI S1-S5 paired 3v4 v1"

    def candidate_rows(self,snapshot,now):
        return candidates(snapshot,now)


def report(root,strategy="all",now=None,*,segment="all"):
    return paired_report(root,strategy,now,segment=segment,version=VERSION,
                         variants=VARIANTS,filename=DMIShadow.filename,
                         title="🧪 Новый тест ADX/DMI · 3 / 4 попытки")
