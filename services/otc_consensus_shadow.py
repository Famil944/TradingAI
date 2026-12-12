"""Frozen prospective same-pair/same-entry votes; never changes live delivery."""
from services.otc_bollinger_live import quality_rejection
from services.otc_community_cycles import signals
from services.otc_delivery_guard import check_data
from services.otc_m1_cycles_shadow import METHODS, STRATEGIES
from services.otc_market import symbol_priority
from services.otc_quality_shadow import QualityShadow
from services.otc_quality_shadow import report as paired_report
from services.otc_shadow_variants import pattern_directions

VERSION="consensus-m1-4v5-v1"
VARIANTS={"base":"Контроль без отбора", "no_conflict":"Нет противоположного сигнала",
          "agreement":"Согласны ≥2 · без противоположного"}


def votes_for(minutes, cutoff):
    closed = [b for b in minutes if b.time+60 <= cutoff]
    decisions = {METHODS[k]:v for k,v in signals(closed,60,cutoff).items() if k in METHODS}
    s1 = pattern_directions(closed,60,cutoff).get("bollinger_reversal")
    if s1 and quality_rejection(s1) is None:
        decisions["S1"] = s1
    votes = {s:decisions.get(s,{}).get("direction") for s in STRATEGIES}
    return decisions, {s:v if v in ("UP","DOWN") else None for s,v in votes.items()}


def candidates(snapshot,now,live_prices=None):
    entry=int(now)//60*60+60
    if snapshot is None or not 15<=entry-now<=20:
        return []
    histories,assets,quotes,end=snapshot
    ranked={}
    for symbol,minutes in histories.items():
        base=dict(symbol=symbol,entry_at=entry,expires_at=entry+300,
                  cycle_seconds=60,feature_asof=entry-60,observed_at=now,
                  gates={"cycle":True})
        if check_data(base,snapshot,now):
            continue
        # All votes exist at the SAME cutoff. Future/forming candles never vote.
        closed=[b for b in minutes if b.time+60<=entry-60]
        decisions, votes = votes_for(closed, entry-60)
        from services.otc_structure_exit import anchor
        structure_exit = anchor(closed)
        # Frozen before entry; future entry prices are joined only by the report.
        from statistics import median
        trs = [max(b.high-b.low, abs(b.high-a.close), abs(b.low-a.close))
               for a,b in zip(closed[-21:],closed[-20:])]
        quote = (live_prices or {}).get(symbol)
        valid_quote = quote is not None and 0 <= now-quote[1] <= 8 and quote[1] <= quote[2] <= now
        lag = dict(version="entry-lag-v2", reference_at=closed[-1].time+60,
                   reference_close=closed[-1].close, scale=median(trs) if trs else None,
                   decision_at=now, decision_price=quote[0] if valid_quote else None,
                   tick_at=quote[1] if valid_quote else None)
        asset=assets[symbol]
        for strategy,direction in votes.items():
            if direction is None:
                continue
            supporters=[s for s,v in votes.items() if v==direction]
            opponents=[s for s,v in votes.items() if v is not None and v!=direction]
            no_conflict=not opponents
            row=dict(base,name=asset.name or symbol,payout=asset.payout,direction=direction,
                version=VERSION+":"+strategy,evidence=decisions[strategy],votes=dict(votes),
                supporters=supporters,opponents=opponents,entry_lag=lag,structure_exit=structure_exit,
                filter_reasons=dict(no_conflict=[] if no_conflict else ["opposing_strategy"],
                    agreement=(["opposing_strategy"] if opponents else [])+(["less_than_two"] if len(supporters)<2 else [])),
                arms=dict(base=True,no_conflict=no_conflict,agreement=no_conflict and len(supporters)>=2),
                experiment=dict(version=VERSION,strategy=strategy,cycle_seconds=60,attempts=5,
                                paired=True,shadow_only=True))
            priority=(symbol_priority(symbol),-asset.payout,symbol)
            # Select baseline BEFORE filtering; don't substitute a winning-looking pair.
            if strategy not in ranked or priority<ranked[strategy][0]:
                ranked[strategy]=(priority,row)
    return [ranked[s][1] for s in sorted(ranked)]


class ConsensusShadow(QualityShadow):
    filename="consensus-shadow.db"
    label="Consensus S1-S5 4v5 v1"

    def __init__(self, root, **kwargs):
        super().__init__(root, **kwargs)
        self.latest_prices = {}
        from services.otc_repeat_diagnostics import RepeatDiagnostics
        self.repeat_diagnostics = (RepeatDiagnostics(self.journal.path, self.clock())
                                   if self.filename == "consensus-shadow.db" else None)

    def observe_tick(self, tick, now):
        super().observe_tick(tick, now)
        import math
        if math.isfinite(tick.price) and tick.price > 0 and 0 <= now-tick.time <= 8:
            self.latest_prices[tick.symbol] = (tick.price, tick.time, now)

    async def tick(self, session, cycles):
        await super().tick(session, cycles)
        if self.repeat_diagnostics is not None and getattr(self, 'collect_enabled', True):
            await self.repeat_diagnostics.collect(self, session, cycles)

    def candidate_rows(self,snapshot,now):
        return candidates(snapshot,now,dict(self.latest_prices))


def report(root,strategy="all",now=None,*,segment="all"):
    text=paired_report(root,strategy,now,segment=segment,version=VERSION,
        variants=VARIANTS,filename=ConsensusShadow.filename,limits=(4,5),
        title="🧪 Согласованность S1–S5 · 4 / 5")
    return text+"\nГолоса по одной паре и минуте входа; только закрытые свечи. Отсутствие сигнала не считается подтверждением. Стратегии могут ошибаться вместе."
