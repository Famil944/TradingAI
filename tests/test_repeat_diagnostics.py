import json
import sqlite3
from unittest.mock import patch

from services.otc_repeat_diagnostics import RepeatDiagnostics, report
from tests.test_consensus_shadow import make, snapshot


def initial():
    row = make({"bb_reentry": {"direction": "UP"}, "exhaustion": {"direction": "UP"}})[
        0
    ]
    return dict(row, entry_at=9000, expires_at=9300)


def test_closed_votes_before_repeat_and_durable_first_check(tmp_path):
    path = tmp_path / "data" / "consensus-shadow.db"
    path.parent.mkdir()
    checker = RepeatDiagnostics(path, 8900)

    def votes(bars, cutoff):
        assert cutoff == 9000 and all(b.time + 60 <= cutoff for b in bars)
        return {}, dict(S1="UP", S2="UP", S3="DOWN", S4=None, S5=None)

    original = initial()
    with patch("services.otc_consensus_shadow.votes_for", side_effect=votes):
        rows = checker.scan([original, original], snapshot(), 9040)
    assert len(rows) == 1 and rows[0]["step"] == 2
    assert not rows[0]["agreement"] and rows[0]["opponents"] == ["S3"]
    checker.record(rows, 9041)
    restarted = RepeatDiagnostics(path, 9042)
    restarted.record([dict(rows[0], opponents=[], agreement=True)], 9042)
    with sqlite3.connect(path) as db:
        stored = json.loads(
            db.execute("SELECT payload FROM repeat_checks").fetchone()[0]
        )
    assert stored["opponents"] == ["S3"]


def test_stale_data_and_late_record_are_not_recovered_as_checks(tmp_path):
    path = tmp_path / "data" / "consensus-shadow.db"
    path.parent.mkdir()
    checker = RepeatDiagnostics(path, 8900)
    original = initial()
    snap = snapshot()
    snap[2]["A"] = 9000
    assert checker.scan([original], snap, 9040) == []
    with patch(
        "services.otc_consensus_shadow.votes_for",
        return_value=({}, dict(S1="UP", S2="UP")),
    ):
        checks = checker.scan([original], snapshot(), 9040)
    checker.record(checks, 9050)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM repeat_checks").fetchone()[0] == 0


def test_report_counts_only_repeats_needed_after_loss(tmp_path):
    path = tmp_path / "data" / "consensus-shadow.db"
    path.parent.mkdir()
    checker = RepeatDiagnostics(path, 8900)
    row = initial()
    with patch(
        "services.otc_consensus_shadow.votes_for",
        return_value=({}, dict(S1="UP", S2="UP")),
    ):
        checks = checker.scan([row], snapshot(), 9040)
    checker.record(checks, 9041)
    with (
        patch(
            "services.otc_quality_recovery.load_evidence",
            return_value=([row], {}, set()),
        ),
        patch(
            "services.otc_strategies_live.evaluate_cycle",
            return_value=(["LOSS", "WIN"], [], "WIN"),
        ),
    ):
        text = report(tmp_path, now=9400)
    assert "Попытка 2: нужна 1, проверена 1" in text
    assert "Попытка 3: нужна 0, проверена 0" in text
    assert "Согласование сохранилось: 1" in text and len(text) < 4096
