from pathlib import Path
from unittest.mock import patch

from services.otc_consensus_refinement import money
from services.otc_repeat_diagnostics import RepeatDiagnostics
from services.otc_strategy import Candle
from services.otc_structure_exit import VERSION, anchor, check, report, simulate
from tests.test_consensus_shadow import make, snapshot


def initial():
    row = make({"bb_reentry": {"direction": "UP"}, "exhaustion": {"direction": "UP"}})[
        0
    ]
    return row


def evidence(broken):
    return dict(version=VERSION, broken=broken)


def test_frozen_anchor_uses_signal_extreme_and_mean_range():
    bars = snapshot()[0]["A"]
    a = anchor(bars)
    assert a["up_level"] == 98 and a["down_level"] == 102 and a["asof"] == 9000
    row = dict(initial(), structure_exit=a)
    assert check(row, [Candle(9000, 100, 100, 97, 97.5)], 9060)["broken"]
    assert not check(row, [Candle(9000, 100, 100, 98, 98)], 9060)["broken"]
    assert check(row, [Candle(9060, 100, 100, 97, 97)], 9060) is None
    row["direction"] = "DOWN"
    assert check(row, [Candle(9000, 100, 103, 100, 103)], 9060)["broken"]
    assert row["structure_exit"] == a  # later price never moves the original anchor


def test_stop_counts_as_loss_and_preserves_known_losses():
    row = initial()
    taken, result = simulate(row, ["LOSS"] * 4, {2: evidence(True)}, 10000)
    assert result == "STOPPED_LOSS" and taken == ["LOSS"]
    assert money(taken, 92, 4)[0] == -100
    # Same stop also discards a later winning opportunity; no winner selection.
    assert simulate(row, ["LOSS", "WIN"], {2: evidence(True)}, 10000) == (taken, result)


def test_win_draw_unknown_and_missing_checks_stop_the_policy():
    row = initial()
    assert simulate(row, ["WIN"], {}, 10000) == (["WIN"], "WIN")
    assert simulate(row, ["DRAW"], {}, 10000) == (["DRAW"], "DRAW")
    assert simulate(row, ["UNKNOWN"], {}, 10000) == (["UNKNOWN"], "UNKNOWN")
    assert simulate(row, ["LOSS", "WIN"], {}, 10000) == (["LOSS"], "MISSING_CHECK")
    assert simulate(row, ["LOSS", "WIN"], {2: evidence(False)}, 10000) == (
        ["LOSS", "WIN"],
        "WIN",
    )
    assert simulate(row, ["LOSS"], {}, row["entry_at"] + 30) == (["LOSS"], "PENDING")


def test_report_pairs_stopped_losses_against_full_losses(tmp_path):
    row = initial()
    path = tmp_path / "data" / "consensus-shadow.db"
    path.parent.mkdir()
    journal = RepeatDiagnostics(path, 9000)
    target = row["entry_at"] + 60
    journal.record(
        [
            dict(
                symbol=row["symbol"],
                entry_at=row["entry_at"],
                direction=row["direction"],
                step=2,
                target=target,
                observed_at=target - 20,
                structure_exit=dict(evidence(True), asof=target - 60),
            )
        ],
        target - 19,
    )
    with (
        patch(
            "services.otc_quality_recovery.load_evidence",
            return_value=([row], {}, set()),
        ),
        patch(
            "services.otc_strategies_live.evaluate_cycle",
            return_value=(["LOSS"] * 4, [], "LOSS"),
        ),
    ):
        text = report(tmp_path, now=10000)
    assert "WR цикла: 0.0% · ✅0 ❌1" in text
    assert "остановлены с убытком: 1" in text
    assert "разница +1400 ₽" in text and "Сокращены полные проигрыши: 1" in text
    assert len(text) < 4096


def test_old_candidates_cannot_be_backfilled_into_new_test(tmp_path):
    row = initial()
    row.pop("structure_exit")
    with patch(
        "services.otc_quality_recovery.load_evidence", return_value=([row], {}, set())
    ):
        assert "Входов: 0" in report(Path(tmp_path), now=10000)
