import sqlite3
from datetime import datetime
from unittest.mock import patch
from services.otc_hourly_study import MSK,record_health,build


def test_coverage_counts_unique_slots_and_does_not_invent_uptime(tmp_path):
    start=datetime(2026,12,5,tzinfo=MSK).timestamp()
    h=dict(at=start,running=True,quote_age=1,catalogue_age=2)
    record_health(tmp_path,h);record_health(tmp_path,h)
    record_health(tmp_path,dict(h,at=start+15,quote_age=10))
    record_health(tmp_path,dict(h,at=start+600,running=False))
    with sqlite3.connect(tmp_path/"data"/"hourly-coverage.db") as db:
        assert db.execute("SELECT COUNT(*),SUM(running),SUM(fresh) FROM samples").fetchone()==(3,2,1)
    report=build(tmp_path,start,start+3600,now=start+4000)
    assert report["coverage"]==[dict(date="2026-12-05",hour=0,expected_slots=240,observed=3,running=2,fresh=1)]


def test_hourly_study_separates_versions_and_excludes_old_cycles(tmp_path):
    start=datetime(2026,12,5,tzinfo=MSK).timestamp()
    def row(ident,entry,outcome,version="v1",duration=240):
        return dict(id=ident,entry_at=entry,sent_at=entry-18,expires_at=entry+duration,
                    seconds=60,strategy="S1",version=version,symbol="A",direction="UP",
                    outcome=outcome,attempts=["LOSS","WIN"] if outcome=="WIN" else ["LOSS"]*4)
    rows=[row("a",start,"WIN"),row("b",start+86400,"LOSS"),row("c",start,"WIN","v2"),
          row("old",start,"WIN",duration=180),row("outside",start+172800,"LOSS")]
    with patch("services.otc_public_stats.main_signals",return_value=rows),patch("services.otc_strategies_live.load_live_signals",return_value=[]):
        data=build(tmp_path,start,start+172800,now=start+172801)
    assert data["totals"]["total"]==3 and data["totals"]["wr"]==200/3
    assert len(data["cohorts"])==2
    assert data["cohorts"][0]["known_days"]==["2026-12-05","2026-12-06"]
    assert data["cohorts"][0]["hour"]==0
    assert data["cohorts"][0]["first_wr"]==0
    assert not data["automatic_hour_filter"]
