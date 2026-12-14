from services.otc_rebound import rebound, watch


def history():
    return [dict(time=i * 60, open=100, high=101, low=99, close=100) for i in range(25)]


def test_rebound_closed_only_and_symmetric():
    bars = history()
    bars[-2].update(low=95, close=96)
    bars[-1].update(open=96, low=95, high=100, close=99)
    assert rebound(bars + [dict(time=1500)], 1500)["rebound"] == "UP"
    for b in bars:
        b.update(
            open=200 - b["open"],
            close=200 - b["close"],
            high=200 - b["low"],
            low=200 - b["high"],
        )
    assert rebound(bars, 1500)["rebound"] == "DOWN"
    bars[-1].update(close=104)
    assert rebound(bars, 1500)["rebound"] is None
    del bars[-5]
    assert rebound(bars, 1500) is None


def test_watch_ignores_confirmation_and_rejects_excess_impulse():
    bars = history()
    bars[-2].update(low=95, close=96)
    assert watch(bars, 1440) == "UP"
    bars[-1].update(close=float("nan"))
    assert watch(bars, 1440) == "UP"
    assert rebound(bars, 1500) is None
    bars[-2].update(low=80, close=81)
    assert watch(bars, 1440) is None


def test_reconstruct_requires_unrevised_pair_and_stops_at_draw():
    import sqlite3
    from contextlib import closing

    from services.otc_rebound import reconstruct

    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE bars(symbol,time,open,revisions,source)")
        db.executemany(
            "INSERT INTO bars VALUES('A',?,?,?,'otcharts_history')",
            [(60, 10, 0), (120, 9, 0), (180, 9, 1), (240, 12, 0)],
        )
        r = dict(symbol="A", entry_at=60, direction="UP", seconds=60)
        ticks = {("A", 120): 8}
        assert reconstruct(db, r, ticks, 1000000)[0] == ["LOSS", "UNKNOWN"]
        db.execute("UPDATE bars SET revisions=0")
        assert reconstruct(db, r, ticks, 1000000)[0] == ["LOSS", "DRAW"]
        ticks["A", 60] = 7
        assert reconstruct(db, r, ticks, 1000000)[0] == ["WIN"]


def test_control_and_rebound_have_independent_four_minute_locks():
    from services.otc_rebound_report import sequential

    rows = [
        dict(entry_at=t, symbol="X", payout=92, rebound=dict(passed=t != 60))
        for t in (60, 120, 300, 360)
    ]
    assert [r["entry_at"] for r in sequential(rows, False)] == [60, 300]
    assert [r["entry_at"] for r in sequential(rows, True)] == [120, 360]


def test_rebound_report_only_counts_new_marked_entries(tmp_path):
    from services.otc_candidate_research import CandidateJournal
    from services.otc_rebound import VERSION
    from services.otc_rebound_report import report
    from services.otc_search_shadow import Search
    from tests.test_selected_portfolio import candidate

    Search(tmp_path, clock=lambda: 990)
    journal = CandidateJournal(tmp_path / "data/community-cycles.db")
    row = candidate(
        "bb_reentry",
        version="bb_reentry-cycles-v1",
        rebound=dict(version=VERSION, passed=True),
    )
    journal.record(
        [row, dict(row, entry_at=1320, expires_at=1560, observed_at=1300, rebound={})]
    )
    journal.samples([(row["symbol"], t, t, t, p) for t, p in [(1020, 1), (1080, 2)]])
    message = report(tmp_path, 2000)
    assert message.count("✅1 ❌0") == 4
    assert "❓1" not in message
