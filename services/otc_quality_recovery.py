"""Audited historical reconstruction; never fabricate live tick samples."""
import math
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from services.otc_validation_report import load


def load_evidence(root, now, filename="quality-shadow.db"):
    path=Path(root)/"data"/filename
    rows,prices=load(path,0,now)
    recovered=set()
    if path.exists():
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='history_recovery'").fetchone():
                for symbol,target,price in db.execute(
                    "SELECT symbol,target,price FROM history_recovery WHERE recovered_at<=? AND target+60<=?",
                    (now,now),
                ):
                    key=(symbol,target)
                    if key not in prices and math.isfinite(price) and price>0:
                        prices[key]=price
                        recovered.add(key)
    return rows,prices,recovered


def recover_history(root, now=None):
    from services.otc_quality_shadow import evaluate, VERSION, STRATEGIES
    now=time.time() if now is None else now
    root=Path(root)
    path=root/"data"/"quality-shadow.db"
    archive=root/"data"/"market-history.db"
    rows,prices,_=load_evidence(root,now)
    unknown=[r for r in rows if r.get("version") in {VERSION+":"+s for s in STRATEGIES}
             and evaluate(r,prices,now,4)[1]=="UNKNOWN"]
    missing={(r["symbol"],r["entry_at"]+60*i) for r in unknown for i in range(5)
             if (r["symbol"],r["entry_at"]+60*i) not in prices and r["entry_at"]+60*i+60<=now}
    evidence=[]
    if archive.exists():
        with closing(sqlite3.connect(archive.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            for symbol,target in sorted(missing):
                bar=db.execute("SELECT open,first_observed,last_observed FROM bars WHERE symbol=? AND time=? "
                               "AND source='otcharts_history' AND revisions=0",(symbol,target)).fetchone()
                if bar and isinstance(bar[0],(int,float)) and math.isfinite(bar[0]) and bar[0]>0:
                    evidence.append((symbol,target,bar[0],now,bar[1],bar[2],"otcharts_history",0))
    if evidence:
        with closing(sqlite3.connect(path,timeout=5)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS history_recovery(symbol TEXT,target INTEGER,price REAL,"
                       "recovered_at REAL,first_observed REAL,last_observed REAL,source TEXT,revisions INTEGER,"
                       "PRIMARY KEY(symbol,target))")
            db.executemany("INSERT OR IGNORE INTO history_recovery VALUES(?,?,?,?,?,?,?,?)",evidence)
            db.commit()
    _,merged,_=load_evidence(root,now)
    return dict(unknown_before=len(unknown),points_saved=len(evidence),
                results=[(r["experiment"]["strategy"],r["entry_at"],
                          evaluate(r,merged,now,3)[1],evaluate(r,merged,now,4)[1]) for r in unknown])
