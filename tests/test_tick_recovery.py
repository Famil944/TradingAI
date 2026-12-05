import sqlite3

from services.otc_unknown_recovery import UnknownRecovery
from tests.test_otc_unknown_recovery import archive


def ticks(root, rows, filename="community-cycles.db"):
    with sqlite3.connect(root / "data" / filename) as db:
        db.execute(
            "CREATE TABLE samples(symbol TEXT,target REAL,tick_at REAL,received_at REAL,price REAL)"
        )
        db.executemany("INSERT INTO samples VALUES(?,?,?,?,?)", rows)


def test_recovers_both_wins_and_losses_from_mixed_evidence(tmp_path):
    archive(tmp_path / "data/market-history.db", [("A", 1200, 100), ("A", 1320, 98)])
    ticks(tmp_path, [("A", 1260, 1260, 1261, 99)])
    r = UnknownRecovery(tmp_path, None, clock=lambda: 2000)
    a, sources, result, audit, missing = r._reconstruct_cycle(
        "A", 1200, 60, "UP", [], [], 2
    )
    assert a == ["LOSS", "LOSS"] and result == "LOSS" and not missing
    assert sources == ["otcharts_history+validated_tick"] * 2
    assert audit[0]["expiry_source"] == "otcharts_tick_recovered"
    assert r._reconstruct_cycle("A", 1200, 60, "DOWN", [], [], 2)[2] == "WIN"


def test_rejects_late_future_and_conflicting_ticks(tmp_path):
    (tmp_path / "data").mkdir()
    ticks(
        tmp_path,
        [
            ("A", 1200, 1200, 1203, 100),
            ("B", 1200, 1199, 1200, 100),
            ("C", 1200, 1200, 1201, 100),
        ],
    )
    ticks(tmp_path, [("C", 1200, 1200, 1201, 101)], "consensus-shadow.db")
    r = UnknownRecovery(tmp_path, None, clock=lambda: 2000)
    assert all(r._price(s, 1200) is None for s in "ABC")


def test_revised_archive_requires_independent_valid_tick(tmp_path):
    archive(tmp_path / "data/market-history.db", [("A", 1200, 100)])
    with sqlite3.connect(tmp_path / "data/market-history.db") as db:
        db.execute("UPDATE bars SET revisions=1")
    r = UnknownRecovery(tmp_path, None, clock=lambda: 2000)
    assert r._price("A", 1200) is None
    ticks(tmp_path, [("A", 1200, 1200, 1201, 99)])
    assert r._price_evidence("A", 1200) == (99, "otcharts_tick_recovered")
