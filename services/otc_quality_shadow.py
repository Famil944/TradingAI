"""Frozen prospective filters and paired 3/4-attempt M1 study; never sends signals."""
import math
import time
from collections import Counter
from pathlib import Path
from statistics import median

from services.otc_candidate_research import TickSampler
from services.otc_m1_cycles_shadow import STRATEGIES
from services.otc_m1_cycles_shadow import candidates as base_candidates
from services.otc_quality_recovery import load_evidence
from services.otc_rsi_shadow import RSIShadow
from services.otc_strategies_live import evaluate_cycle
from services.otc_strategy import aggregate, ema

VERSION = "quality-paired-3v4-v1"
VARIANTS = {"base": "Без фильтра", "regime": "Режим рынка",
            "volatility": "Режим + волатильность", "context": "+ M5/M15/H1"}


def context_features(minutes, cutoff):
    bars = [b for b in minutes if b.time+60 <= cutoff]
    recent = bars[-60:]
    if len(recent) < 60 or recent[-1].time+60 != cutoff or any(
            b.time-a.time != 60 for a,b in zip(recent,recent[1:])):
        return None
    if any(not all(math.isfinite(v) and v > 0 for v in (b.open,b.high,b.low,b.close))
           or not b.low <= min(b.open,b.close) <= max(b.open,b.close) <= b.high for b in bars):
        return None
    values = [b.close for b in recent]
    changes = [abs(b-a) for a,b in zip(values[-21:],values[-20:])]
    efficiency = abs(values[-1]-values[-21])/sum(changes) if sum(changes) else 0
    fast, slow = ema(values,20), ema(values,50)
    direction = 1 if fast > slow else -1 if fast < slow else 0
    tr = [max(b.high-b.low,abs(b.high-a.close),abs(b.low-a.close))
          for a,b in zip(recent,recent[1:])]
    scale = median(tr[-21:-1])
    result = dict(efficiency=efficiency, trend=direction,
                  range_ratio=tr[-1]/scale if scale else None,
                  close=values[-1], ema20=fast, ema50=slow,
                  hour_minute=int((cutoff+60)%3600//60), cutoff=cutoff)
    for seconds in (300,900,3600):
        grouped = aggregate(bars,seconds)[-20:]
        valid = (len(grouped)>=10 and grouped[-1].time+seconds == cutoff//seconds*seconds
                 and all(b.time-a.time == seconds for a,b in zip(grouped,grouped[1:])))
        key = str(seconds)
        if not valid:
            result[key] = None
            continue
        closes = [b.close for b in grouped]
        short, long = ema(closes,5), ema(closes,10)
        result[key] = dict(trend=1 if short>long else -1 if short<long else 0,
                           ema5=short, ema10=long, close=closes[-1],
                           last_closed=grouped[-1].time+seconds)
    return result


def decisions(strategy, direction, features):
    """Fixed hypotheses, not a trained probability or a claim of superiority."""
    if features is None:
        return {k:["missing_features"] for k in VARIANTS if k != "base"}
    sign = 1 if direction == "UP" else -1
    reversal = strategy in ("S1","S2","S5")
    regime = []
    if reversal and features["efficiency"] >= .6 and features["trend"] == -sign:
        regime.append("opposing_persistent_trend")
    if not reversal and (features["efficiency"] < .25 or features["trend"] != sign):
        regime.append("trend_not_confirmed")
    volatility = list(regime)
    ratio = features["range_ratio"]
    if ratio is None or not .25 <= ratio <= 2.5:
        volatility.append("abnormal_candle_range")
    context = list(volatility)
    for tf in ("300","900","3600"):
        frame = features[tf]
        if frame is None:
            context.append("missing_closed_"+tf)
        elif frame["trend"] == -sign:
            context.append("opposing_"+tf)
    return dict(regime=regime, volatility=volatility, context=context)


def candidates(snapshot, now):
    rows = []
    features_by_symbol = {}
    for original in base_candidates(snapshot,now):
        row = dict(original)
        strategy = original["experiment"]["strategy"]
        if row["symbol"] not in features_by_symbol:
            features_by_symbol[row["symbol"]] = context_features(snapshot[0][row["symbol"]], row["feature_asof"])
        features = features_by_symbol[row["symbol"]]
        rejected = decisions(strategy,row["direction"],features)
        # Save rejected arms too. All arms use the SAME candidate and four-minute slot.
        row.update(version=VERSION+":"+strategy, expires_at=row["entry_at"]+240,
                   features=features, filter_reasons=rejected,
                   quote_age=now-snapshot[2][row["symbol"]], decision_at=now,
                   arms={k: not rejected.get(k,[]) for k in VARIANTS},
                   experiment=dict(version=VERSION,strategy=strategy,cycle_seconds=60,
                                   attempts=4,shadow_only=True,paired=True))
        end = snapshot[3]
        if end and row["expires_at"]+60 > end:
            continue
        rows.append(row)
    return rows


class FourAttemptSampler(TickSampler):
    def register(self, records, now):
        records = list(records)
        super().register(records,now)
        for row in records:
            if row.get("gates") and row.get("experiment",{}).get("attempts") == 4:
                for i in range(5):
                    target = row["entry_at"]+60*i
                    if target > now:
                        self.targets.setdefault(row["symbol"],set()).add(target)


class QualityShadow(RSIShadow):
    filename = "quality-shadow.db"
    label = "Quality S1-S5 paired 3v4"

    def __init__(self, root, clock=time.time):
        super().__init__(root,clock)
        self.sampler = FourAttemptSampler()
        self.sampler.register(self.journal.pending_future(clock()),clock())

    def candidate_rows(self, snapshot, now):
        return candidates(snapshot,now)


def evaluate(row, prices, now, attempts):
    states, _, result = evaluate_cycle(dict(row,seconds=60),prices,now,max_attempts=attempts)
    return states,result



def rate(counts):
    known = counts["WIN"]+counts["LOSS"]
    return f"{100*counts['WIN']/known:.1f}%" if known else "—"


def report(root, strategy="all", now=None, *, segment="all",
           version=VERSION, variants=None, filename="quality-shadow.db", title="🧪 Качество · 3 / 4 попытки", limits=(3,4), strategies=STRATEGIES):
    variants = VARIANTS if variants is None else variants
    now = time.time() if now is None else now
    rows,prices,recovered = load_evidence(root,now,filename)
    rows = [r for r in rows if r.get("version") in {version+":"+s for s in strategies}
            and strategy in ("all",r["experiment"]["strategy"])
            and (segment == "all" or int(r["entry_at"]%3600//60) >= 55)]
    archive_path = Path(root)/"data"/"market-history.db"
    evaluated = {}
    def outcome_for(row, limit):
        key = (row["symbol"],row["entry_at"],row["direction"],limit)
        if key not in evaluated:
            evaluated[key] = evaluate_cycle(dict(row,seconds=60),prices,now,
                                           archive_path,max_attempts=limit)
        return evaluated[key]
    any_history = False
    lines = [title, "M1 · "+(" / ".join(strategies) if strategy=="all" else strategy),
             "Попытки всего, включая первый вход · отдельный фон",
             "С начала этого теста · не статистика основной рассылки",
             "Входы на 55–59 минуте часа" if segment == "nearhour" else "Все минуты часа", ""]
    for arm,label in variants.items():
        selected = [r for r in rows if r["arms"].get(arm)]
        first = Counter()
        for row in selected:
            states, _, _ = outcome_for(row, limits[0])
            if states:
                first[states[0]] += 1
        lines.append(f"{label}: отобрано {len(selected)}/{len(rows)} · WR первой {rate(first)}")
        for limit in limits:
            c,stages = Counter(),Counter()
            pnl = 0
            history_count = 0
            for row in selected:
                states,sources,state = outcome_for(row,limit)
                c[state]+=1
                if "otcharts_history" in sources or any((row["symbol"],row["entry_at"]+60*i) in recovered for i in range(len(states)+1)):
                    history_count += 1
                    any_history = True
                if state == "WIN":
                    stages[len(states)]+=1
                if state in ("WIN","LOSS","DRAW"):
                    pnl += sum(row["payout"]/100 if s=="WIN" else -1 if s=="LOSS" else 0 for s in states)
            lines.append(f"×{limit}: WR {rate(c)} · ✅{c['WIN']} ❌{c['LOSS']} · ⏳{c['PENDING']} ➖{c['DRAW']} ❔{c['UNKNOWN']}")
            if history_count:
                lines.append(f"Из них расчёт по историческим ценам: {history_count}")
            lines.append("Победы: "+" / ".join(f"{i}: {stages[i]}" for i in range(1,limit+1)))
            lines.append(f"Модель равной ставки: {pnl:+.2f} ед. (только известные циклы)")
        paired=Counter()
        extension=Counter()
        for row in selected:
            a=outcome_for(row,limits[0])[2]
            b=outcome_for(row,limits[-1])[2]
            if a in ("WIN","LOSS") and b in ("WIN","LOSS"):
                paired[(a,b)]+=1
            if a=="LOSS":
                extension[b]+=1
        n=sum(paired.values())
        if n:
            wa=sum(v for (a,b),v in paired.items() if a=="WIN")
            wb=sum(v for (a,b),v in paired.items() if b=="WIN")
            lines.append(f"На общих {n} исходах: ×{limits[0]} {100*wa/n:.1f}% → ×{limits[-1]} {100*wb/n:.1f}%")
        if not n:
            lines.append("Общих завершённых WIN/LOSS пока нет")
        lines.append(f"Попытка {limits[-1]} нужна: {sum(extension.values())}; спасла {extension['WIN']}, проиграна {extension['LOSS']}, ничья {extension['DRAW']}, ждёт {extension['PENDING']}, нет цены {extension['UNKNOWN']}")
        lines.append("")
    lines += ["WR = WIN/(WIN+LOSS). Ожидание, ничьи и ❔ исключены.",
              "Повтор после LOSS; WIN, ничья или ❔ останавливают цикл.",
              "Выплата в модели фиксирована при прогнозе; это не результат счёта.",
              "Дополнительные попытки увеличивают возможный убыток. Попытки зависимы.",
              "300 исходов — ориентир объёма, не гарантия. Совпадающие сигналы зависимы.",
              f"Общий слот: {max(limits)} мин. Одинаковые входы для обоих вариантов.",
              "Фильтры заморожены v1. Автопереноса в основу нет."]
    if any_history:
        lines.append("Помеченная история — расчёт по архивным ценам, не исполненные сделки.")
    return "\n".join(lines)
