import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from services.otc_candidate_research import CandidateJournal
from services.otc_quality_recovery import load_evidence
from services.otc_s2_divergence import (
    VERSION,
    S2DivergenceShadow,
    feature,
    report,
    rsi_series,
)
from services.otc_selected_portfolio import S5Control
from services.otc_strategies_live import LiveStrategyPublisher
from services.otc_strategy import Candle, rsi
from tests.test_selected_portfolio import candidate


def bars():
    result = [Candle(i * 60, 100, 101, 99, 100) for i in range(75)]
    result[50] = Candle(3000, 100, 101, 90, 100)
    result[70] = Candle(4200, 100, 101, 89, 100)
    return result


def test_wilder_series_matches_existing_rsi():
    values = [100 + (i % 11) - 0.04 * i for i in range(100)]
    series = rsi_series(values)
    assert series[:14] == [None] * 14
    for i in range(14, len(values)):
        assert series[i] == pytest.approx(rsi(values[: i + 1], 14))


def test_pivots_confirmation_future_and_both_directions():
    b = bars()
    values = [50.0] * 75
    values[50] = 25
    values[70] = 30
    with patch("services.otc_s2_divergence.rsi_series", return_value=values):
        result = feature(b, 4500, "UP")
        assert result["passed"] and result["confirmed_at"] == 4380
        assert feature(b + [Candle(4500, 100, 200, 1, 100)], 4500, "UP") == result
        assert not feature(b, 4320, "UP")["passed"]  # second pivot not yet confirmed
    mirrored = [
        Candle(c.time, 200 - c.open, 200 - c.low, 200 - c.high, 200 - c.close)
        for c in b
    ]
    with patch(
        "services.otc_s2_divergence.rsi_series", return_value=[100 - v for v in values]
    ):
        assert feature(mirrored, 4500, "DOWN")["passed"]


def test_gap_stale_and_no_divergence_rejected():
    b = bars()
    assert not feature(b, 4500, "UP")["passed"]
    assert not feature(b[:20] + b[21:], 4500, "UP")["passed"]
    assert not feature(b, 4560, "UP")["passed"]
    values = [50.0] * 90
    values[50] = 25
    values[70] = 30
    b.extend(Candle(i * 60, 100, 101, 99, 100) for i in range(75, 90))
    with patch("services.otc_s2_divergence.rsi_series", return_value=values):
        assert feature(b, 5400, "UP")["reason"] == "pivots_too_far_or_old"


def tagged(passed=True, **changes):
    return candidate(
        "bb_reentry",
        divergence=dict(version=VERSION, asof=960, passed=passed),
        **changes,
    )


def test_capture_only_published_s2_and_no_shadow_cooldown(tmp_path):
    async def run():
        now = [1000]
        observer = S2DivergenceShadow(tmp_path, clock=lambda: now[0])
        observer.observe_published(tagged(), "first", 1000)
        observer.observe_published(tagged(), "first", 1000)
        observer.observe_published(candidate("triple_agreement"), "not-s2", 1000)
        observer.observe_published(candidate("bb_reentry"), "no-feature", 1000)
        second = tagged(False, entry_at=1080, expires_at=1320)
        second["divergence"]["asof"] = 1020
        observer.observe_published(second, "second", 1001)
        assert 1260 in observer.sampler.targets["AUDCAD_otc"]
        await observer.tick(None, None)
        rows, _, _ = load_evidence(tmp_path, 1010, observer.filename)
        assert len(rows) == 2
        assert sum(r["arms"]["divergence"] for r in rows) == 1
        restart = S2DivergenceShadow(tmp_path, clock=lambda: 1010)
        assert (
            restart.started_at == 1000 and 1320 in restart.sampler.targets["AUDCAD_otc"]
        )

    asyncio.run(run())


def test_publisher_hook_and_paired_four_attempt_settlement(tmp_path):
    async def run():
        now = [1001]
        source = CandidateJournal(tmp_path / "data/community-cycles.db")
        source.record([tagged()])
        observer = S2DivergenceShadow(tmp_path, clock=lambda: now[0])
        publisher = LiveStrategyPublisher(tmp_path, clock=lambda: now[0])
        publisher.divergence_observer = observer
        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=7))
        )
        await publisher.publish(bot, 1)
        await observer.tick(None, None)
        bot.send_message.assert_awaited_once()
        for i, t in enumerate(range(1020, 1261, 60)):
            now[0] = t
            observer.observe_tick(
                SimpleNamespace(symbol="AUDCAD_otc", time=t, price=100 - i), t
            )
        now[0] = 1261
        await observer.flush()
        text = report(tmp_path, now=1261)
        assert "пропуски: 0" in text and text.count("✅ 0 / ❌ 1") == 4
        assert text.count("-2537.50 ₽") == 2
        assert len(text) < 4096
        assert not observer.queue

    asyncio.run(run())


def test_capture_failure_never_blocks_owner_or_subscriber(tmp_path):
    async def run():
        source = CandidateJournal(tmp_path / "data/community-cycles.db")
        source.record([tagged()])
        relay = SimpleNamespace(publish_now=AsyncMock())
        publisher = LiveStrategyPublisher(
            tmp_path, clock=lambda: 1001, subscriber_relay=relay
        )
        publisher.divergence_observer = SimpleNamespace(
            observe_published=lambda *a: 1 / 0
        )
        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=7))
        )
        await publisher.publish(bot, 1)
        relay.publish_now.assert_awaited_once()

    asyncio.run(run())


def test_s5_control_can_persist_a_matching_signal(tmp_path):
    control = S5Control(tmp_path, clock=lambda: 1000)
    with patch(
        "services.otc_community_cycles.prepare", return_value=[candidate("exhaustion")]
    ):
        rows = control.candidate_rows(None, 1000)
    assert len(control.journal.record(rows)) == 1


def test_s5_live_and_divergence_are_isolated_from_s2(tmp_path):
    from services.otc_live_policy import PAUSED_METHODS, S5_LIVE_VERSION
    from services.otc_s2_divergence import S5DivergenceShadow
    from services.otc_strategies_live import load_live_signals

    async def run():
        now = [1001]
        s2 = S2DivergenceShadow(tmp_path, clock=lambda: now[0])
        s5 = S5DivergenceShadow(tmp_path, clock=lambda: now[0])
        row = tagged()
        row["experiment"]["method"] = "exhaustion"
        row["version"] = "exhaustion-cycles-v1"
        source = CandidateJournal(tmp_path / "data/community-cycles.db")
        source.record([row, tagged()])
        publisher = LiveStrategyPublisher(
            tmp_path, clock=lambda: now[0], paused_methods=PAUSED_METHODS
        )
        publisher.divergence_observer = s2
        publisher.s5_divergence_observer = s5
        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=7))
        )
        await publisher.publish(bot, 1)
        await s2.flush()
        await s5.flush()
        records = load_live_signals(publisher.journal.path)
        assert (
            next(r for r in records if r["strategy"] == "exhaustion")["version"]
            == S5_LIVE_VERSION
        )
        for observer in (s2, s5):
            rows, _, _ = load_evidence(tmp_path, 1010, observer.filename)
            assert len(rows) == 1 and rows[0]["experiment"]["method"] == observer.method
            assert rows[0]["version"] == observer.record_version
        text = report(tmp_path, now=1010, observer_type=S5DivergenceShadow)
        assert "Отправлено S5: 1 · в тесте: 1 · пропуски: 0" in text
        assert "Все S2" not in text

    asyncio.run(run())


def test_restored_s5_has_new_statistics_only():
    from bot import community
    from services.otc_live_policy import LIVE_VERSION, S5_LIVE_VERSION

    assert community.portfolio_row(
        {"strategy": "exhaustion", "version": S5_LIVE_VERSION}, "global"
    )
    assert not community.portfolio_row(
        {"strategy": "exhaustion", "version": LIVE_VERSION}, "global"
    )
    assert community.portfolio_row(
        {"strategy": "exhaustion", "version": "independent-cycles-four-attempts-v3"},
        "archive",
    )
