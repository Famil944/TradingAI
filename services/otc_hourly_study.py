"""Read-only performance study plus sampled runtime coverage; no trading gates."""
import argparse
import json
import math
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

MSK=ZoneInfo("Europe/Moscow")
ROOT=Path(__file__).resolve().parents[1]


def record_health(root,health):
    path=Path(root)/"data"/"hourly-coverage.db"
    path.parent.mkdir(parents=True,exist_ok=True)
    at=health["at"]
    def valid_age(value,limit):
        return isinstance(value,(int,float)) and math.isfinite(value) and 0<=value<=limit
    fresh=bool(health.get("running") and valid_age(health.get("quote_age"),8)
               and valid_age(health.get("catalogue_age"),60))
    with closing(sqlite3.connect(path,timeout=2)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS samples(slot INTEGER PRIMARY KEY,at REAL,running INTEGER,fresh INTEGER)")
        db.execute("INSERT OR IGNORE INTO samples VALUES(?,?,?,?)",
                   (int(at)//15,at,int(bool(health.get("running"))),int(fresh)))
        db.commit()


def summarize(rows):
    outcomes=Counter(r["outcome"] for r in rows)
    wins,losses=outcomes["WIN"],outcomes["LOSS"]
    first=Counter(r["attempts"][0] for r in rows if r.get("attempts"))
    known=wins+losses
    dates={datetime.fromtimestamp(r["entry_at"],MSK).date().isoformat()
           for r in rows if r["outcome"] in ("WIN","LOSS")}
    return dict(total=len(rows),win=wins,loss=losses,known=known,
        unknown=outcomes["UNKNOWN"],pending=outcomes["PENDING"],draw=outcomes["DRAW"],
        wr=100*wins/known if known else None,
        first_win=first["WIN"],first_loss=first["LOSS"],
        first_wr=100*first["WIN"]/(first["WIN"]+first["LOSS"]) if first["WIN"]+first["LOSS"] else None,
        known_days=sorted(dates),
        unique_entries=len({(r["symbol"],r["entry_at"],r["direction"]) for r in rows}),
        stages=dict(Counter(len(r["attempts"]) for r in rows
            if r["outcome"]=="WIN" and r.get("attempts") and r["attempts"][-1]=="WIN")))


def build(root,since,until,now=None):
    from services.otc_attempts import attempt_limit
    from services.otc_public_stats import main_signals
    from services.otc_strategies_live import load_live_signals
    now=time.time() if now is None else now
    root=Path(root)
    rows=main_signals(root/"data"/"bollinger-cycles.db")+load_live_signals(root/"data"/"community-live.db")
    rows=[r for r in rows if since<=r["entry_at"]<until and r["seconds"]==60 and attempt_limit(r)==4]
    coverage=defaultdict(Counter)
    path=root/"data"/"hourly-coverage.db"
    if path.exists():
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            for at,running,fresh in db.execute("SELECT at,running,fresh FROM samples WHERE at>=? AND at<?",(since,until)):
                dt=datetime.fromtimestamp(at,MSK)
                key=(dt.date().isoformat(),dt.hour)
                coverage[key].update(observed=1,running=running,fresh=fresh)
    groups=defaultdict(list)
    for r in rows:
        dt=datetime.fromtimestamp(r["entry_at"],MSK)
        groups[(r["strategy"],r["version"],dt.hour)].append(r)
    cohorts=[]
    for (strategy,version,hour),subset in sorted(groups.items()):
        daily=defaultdict(list)
        for r in subset:
            daily[datetime.fromtimestamp(r["entry_at"],MSK).date().isoformat()].append(r)
        cohorts.append(dict(strategy=strategy,version=version,hour=hour,**summarize(subset),
                            daily={date:summarize(x) for date,x in sorted(daily.items())}))
    return dict(generated_at=now,since=since,until=until,timezone="Europe/Moscow",
        cycle_seconds=60,max_attempts=4,automatic_hour_filter=False,
        notes=["Only delivered primary signals; shadows excluded.",
               "Coverage is sampled every 15 seconds, not proof of continuous uptime.",
               "Missing coverage is unknown downtime, not zero losses.",
               "Same-entry strategies are correlated; do not treat as independent evidence.",
               "Compare frozen strategy versions and different days before selecting hours."],
        totals=summarize(rows),cohorts=cohorts,
        coverage=[dict(date=date,hour=hour,expected_slots=240,**c) for (date,hour),c in sorted(coverage.items())])


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--since",required=True,help="First Moscow date, YYYY-MM-DD")
    parser.add_argument("--until",help="Exclusive Moscow date; default today 00:00")
    args=parser.parse_args()
    since=datetime.fromisoformat(args.since).replace(tzinfo=MSK).timestamp()
    end=datetime.fromisoformat(args.until).replace(tzinfo=MSK) if args.until else datetime.now(MSK).replace(hour=0,minute=0,second=0,microsecond=0)
    until=end.timestamp()
    if until<since or until>time.time():
        parser.error("Require since <= until <= now")
    data=build(ROOT,since,until)
    folder=ROOT/"logs"/"hourly-study"
    folder.mkdir(parents=True,exist_ok=True)
    destination=folder/(end.strftime("%Y-%m-%d")+".json")
    destination.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding="utf-8")
    print(destination)
    print(json.dumps(data["totals"],ensure_ascii=False))
