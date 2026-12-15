import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from services.otc_candidate_research import CandidateJournal
from services.otc_hourly_study import record_health
from services.otc_lab import Lab, features, health, report, stats
from services.otc_strategies_live import LiveStrategyPublisher, load_live_signals
from services.otc_strategy import Candle
from tests.test_selected_portfolio import candidate


def test_strong_downtrend_only_blocks_up_and_ignores_future():
    bars = [Candle(t * 60, 1000 - t, 1001 - t, 999 - t, 1000 - t) for t in range(600)]
    entry = 36060
    up = features(bars, entry, "UP")
    assert up["trend"] is False
    assert features(bars, entry, "DOWN")["trend"] is True
    assert features(bars + [Candle(36000, 1, 9999, 1, 9999)], entry, "UP") == up
    assert features(bars[:-3], entry, "UP")["trend"] is None
    assert features(bars[:-1], entry, "UP")["bounce"] is None


def test_hour_uses_entry_and_wicks_are_directional():
    entry = 16 * 3600
    bars = [Candle(entry - 120, 14, 20, 10, 18)]
    row = features(bars, entry, "UP")
    assert row["bounce"] and not row["hours"]
    assert features(bars, entry - 60, "UP")["hours"]
    assert not features(bars, entry, "DOWN")["bounce"]
    assert features([Candle(entry - 120, 16, 20, 10, 12)], entry, "DOWN")["bounce"]


def test_closed_equity_and_unknown_are_separate():
    rows = [
        dict(entry_at=i * 300, attempts=a, outcome=a[-1])
        for i, a in enumerate(
            [
                ["LOSS"] * 3 + ["WIN"],
                ["LOSS"] * 4,
                ["LOSS", "DRAW"],
                ["LOSS", "UNKNOWN"],
            ]
        )
    ]
    text, n, days = stats(rows)
    assert (n, days) == (2, 1)
    assert "-2175.00" in text and "2637.50" in text and "-100.00" in text
    assert "0 / 0 / 0 / 1" in text


def test_published_only_paired_report_survives_restart_and_recovery(tmp_path):
    pub = LiveStrategyPublisher(tmp_path, clock=lambda: 1001)
    lab = Lab(tmp_path, 999)
    for i, method in enumerate(["bb_reentry", "exhaustion", "triple_agreement"]):
        ident = pub.journal.reserve(candidate(method), 1000)
        pub.journal.sent(ident, 1001, i + 1)
        pub.journal.save_outcome(ident, ["LOSS", "UNKNOWN"], [], "UNKNOWN", 1261)
        lab.record(ident, 1020, "UP", [Candle(900, 19, 20, 10, 11)], 1000, 998, 600)
        lab.record(ident, 1020, "UP", [Candle(900, 14, 20, 10, 18)], 1000, 998, 600)
    pub.journal.reserve(candidate("bb_reentry", entry_at=1320, expires_at=1560), 1300)
    Lab(tmp_path, 1500)
    before = report(tmp_path, now=1600)
    assert "отправлено 1, без замера 0" in before and "❔1" in before
    assert "1 уникальных" in before and "совпали модели" not in before
    pub.journal.save_outcome(ident, ["LOSS"] * 4, [], "LOSS", 1601)
    after = report(tmp_path, "Трио", 1602)
    assert "Отсеяно ❌1 и ✅0" in after and "совпали модели 1" in after
    assert "Без 00" not in after and "Антитренд M5 · прошло 0/0" in after
    assert len(after) < 4096


def test_live_publication_freezes_before_send_and_survives_lab_error(tmp_path):
    async def run(fail):
        root = tmp_path / str(fail)
        source = CandidateJournal(root / "data/community-cycles.db")
        source.record([candidate("bb_reentry")])
        lab = Lab(root, 990)
        pub = LiveStrategyPublisher(root, clock=lambda: 1001)
        pub.lab = lab
        if fail:
            lab.record = Mock(side_effect=RuntimeError())
        symbol = "AUDCAD_otc"
        bars = [Candle(t, 14, 20, 10, 18) for t in range(-2640, 960, 60)]
        asset = SimpleNamespace(open=True, observed_at=1000, payout=92)
        pub.snapshot_provider = lambda: (
            {symbol: bars},
            {symbol: asset},
            {symbol: 999},
            None,
        )

        async def send(*args, **kwargs):
            bars.clear()
            return SimpleNamespace(message_id=7)

        pub.subscriber_relay = SimpleNamespace(publish_now=AsyncMock())
        await pub.publish(SimpleNamespace(send_message=send), 1)
        pub.subscriber_relay.publish_now.assert_awaited_once()
        assert len(load_live_signals(root / "data/community-live.db")) == 1
        text = report(root, now=1010)
        assert ("без замера 1" if fail else "Сильный отскок · прошло 1/1") in text

    asyncio.run(run(False))
    asyncio.run(run(True))


def test_coverage_distinguishes_stale_and_missing(tmp_path):
    h = dict(at=900, running=True, quote_age=1, catalogue_age=4)
    record_health(tmp_path, h)
    record_health(tmp_path, dict(h, at=915, quote_age=None))
    path = tmp_path / "logs/runtime-health.json"
    path.parent.mkdir()
    path.write_text(json.dumps(h))
    assert "свежих 1, несвежих 1, нет записи 238" in health(tmp_path, 930)
    assert "устарел" in health(tmp_path, 960)


def test_lab_navigation(tmp_path, monkeypatch):
    from bot import otc_commands

    monkeypatch.setattr(otc_commands, "ROOT", tmp_path)
    Lab(tmp_path, 999)
    actions = [b.callback_data for row in otc_commands.research_rows() for b in row]
    assert "otc:lab:S2" in actions
    for name in ("Трио", "S2", "S5"):
        message = SimpleNamespace(chat=SimpleNamespace(id=1), edit_text=AsyncMock())
        query = SimpleNamespace(
            message=message, data=f"otc:lab:{name}", answer=AsyncMock()
        )
        asyncio.run(otc_commands.callback(query))
        call = message.edit_text.await_args
        assert f"Лаборатория · {name}" in call.args[0]
        assert ("Без 00" in call.args[0]) == (name == "S2")
        assert (
            call.kwargs["reply_markup"].inline_keyboard[1][0].callback_data
            == query.data
        )


def test_countertrend_closed_only_mirrored_and_gap():
    bars = [Candle(60 * i, 100 - i, 101 - i, 99 - i, 100 - i) for i in range(31)]
    entry = 1920
    assert features(bars, entry, "UP")["countertrend_v1"]["flagged"]
    assert not features(bars, entry, "DOWN")["countertrend_v1"]["flagged"]
    assert features(bars + [Candle(1860, 1, 1, 1, 1)], entry, "UP")["countertrend_v1"][
        "flagged"
    ]
    assert features(bars[:8] + bars[9:], entry, "UP")["countertrend_v1"] is None
    bars[-1] = Candle(1800, 70, 75, 69, 70)
    assert not features(bars, entry, "UP")["countertrend_v1"]["flagged"]
    rising = [Candle(60 * i, 100 + i, 101 + i, 99 + i, 100 + i) for i in range(31)]
    assert features(rising, entry, "DOWN")["countertrend_v1"]["flagged"]


def test_countertrend_is_prospective_and_paired(tmp_path):
    pub = LiveStrategyPublisher(tmp_path, clock=lambda: 1001)
    lab = Lab(tmp_path, 990)
    for i, entry in enumerate([900, 1200, 1500, 1800]):
        when = entry - 20
        ident = pub.journal.reserve(
            candidate(entry_at=entry, expires_at=entry + 240, observed_at=when), when
        )
        pub.journal.sent(ident, when + 1, i + 1)
        result = ["LOSS"] * 4 if i == 1 else ["WIN"]
        pub.journal.save_outcome(ident, result, [], result[-1], entry + 241)
        bars = [
            Candle(entry - 1920 + 60 * j, 100 - j, 101 - j, 99 - j, 100 - j)
            for j in range(31)
        ]
        if i == 2:
            bars[-1] = Candle(entry - 120, 70, 75, 69, 70)
        if i != 3:
            lab.record(ident, entry, "UP", bars, when, when, when)
    Lab(tmp_path, 2200)
    text = report(tmp_path, "Трио", 2300)
    assert "Контроль · 50.0% ✅1 ❌1" in text
    assert "Остались бы · 100.0% ✅1 ❌0" in text
    assert "Пропустили бы · 0.0% ✅0 ❌1" in text
    assert "Без замера 1" in text
    assert "Пропустили бы" not in report(tmp_path, "S2", 2300)
