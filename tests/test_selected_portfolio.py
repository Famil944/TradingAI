import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from services.otc_candidate_research import CandidateJournal
from services.otc_community_cycles import VERSION
from services.otc_grouped_cards import GroupedCards, unique_entries
from services.otc_live_policy import LIVE_VERSION, PAUSED_METHODS, S5_LIVE_VERSION
from services.otc_selected_portfolio import S5Control, triple_candidates
from services.otc_strategies_live import LiveStrategyPublisher, load_live_signals
from services.otc_subscribers import Subscribers


def candidate(method="triple_agreement", **extra):
    return dict(
        dict(
            symbol="AUDCAD_otc",
            direction="UP",
            observed_at=1000,
            entry_at=1020,
            expires_at=1260,
            gates={"cycle": True},
            payout=92,
            version=method + "-v1",
            experiment=dict(
                version=VERSION, method=method, cycle_seconds=60, attempts=4
            ),
        ),
        **extra,
    )


def test_exact_triple_requires_all_three_and_no_opponent():
    base = candidate(supporters=["S1", "S2", "S5"], opponents=[])
    rows = [
        base,
        dict(base),
        dict(base, supporters=["S1", "S2"]),
        dict(base, supporters=["S1", "S2", "S5", "S3"]),
        dict(base, opponents=["S4"]),
    ]
    with patch("services.otc_consensus_shadow.candidates", return_value=rows):
        selected = triple_candidates(None, 1000)
    assert len(selected) == 1
    assert selected[0]["expires_at"] - selected[0]["entry_at"] == 240
    assert selected[0]["experiment"]["method"] == "triple_agreement"
    assert selected[0]["version"] == LIVE_VERSION


def test_moscow_noon_pause_by_entry_keeps_existing_cycles(tmp_path):
    from datetime import datetime

    async def run():
        noon = int(datetime.fromisoformat("2026-12-13T12:00:00+03:00").timestamp())
        now = [noon - 79]
        source = CandidateJournal(tmp_path / "data/community-cycles.db")
        relay = SimpleNamespace(publish_now=AsyncMock())
        engine = LiveStrategyPublisher(tmp_path, clock=lambda: now[0], subscriber_relay=relay)
        bot = SimpleNamespace(
            signal_cards=GroupedCards(tmp_path / "data/cards.db"),
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=7)),
            edit_message_text=AsyncMock(),
        )
        for offset, expected in [(-60, 3), (0, 3), (3540, 3), (3600, 6)]:
            entry = noon + offset
            now[0] = entry - 19
            source.record([
                candidate(m, entry_at=entry, expires_at=entry+240, observed_at=now[0])
                for m in ("bb_reentry", "exhaustion", "triple_agreement")
            ])
            await engine.publish(bot, 1)
            assert relay.publish_now.await_count == expected
            assert bot.send_message.await_count == expected // 3
            assert len(load_live_signals(engine.journal.path)) == expected
            if offset == 0:
                source.samples([
                    ("AUDCAD_otc", t, t, t, 100-i)
                    for i, t in enumerate(range(noon-60, noon+181, 60))
                ])
                now[0] = noon + 181
                await engine.settle()
                assert all(r["attempts"] == ["LOSS"] * 4
                           for r in load_live_signals(engine.journal.path))

    asyncio.run(run())


def test_live_pair_one_card_four_losses_and_restarts(tmp_path):
    async def run():
        now = [1001]
        source = CandidateJournal(tmp_path / "data/community-cycles.db")
        source.record(
            [
                candidate(m)
                for m in [
                    "triple_agreement",
                    "bb_reentry",
                    "exhaustion",
                    "break_retest",
                    "ema_pullback",
                ]
            ]
        )
        bot = SimpleNamespace(
            signal_cards=GroupedCards(tmp_path / "data/cards.db"),
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=7)),
            edit_message_text=AsyncMock(),
        )
        engine = LiveStrategyPublisher(
            tmp_path, clock=lambda: now[0], paused_methods=PAUSED_METHODS
        )
        await engine.publish(bot, 1)
        assert bot.send_message.await_count == 1
        rows = load_live_signals(engine.journal.path)
        assert {r["strategy"] for r in rows} == {
            "triple_agreement",
            "bb_reentry",
            "exhaustion",
        }
        assert {r["version"] for r in rows} == {LIVE_VERSION, S5_LIVE_VERSION}
        assert len(unique_entries(rows)) == 1
        await engine.publish(bot, 1)
        assert bot.send_message.await_count == 1
        source.samples(
            [
                ("AUDCAD_otc", t, t, t, 100 - i)
                for i, t in enumerate(range(1020, 1261, 60))
            ]
        )
        now[0] = 1201
        await engine.settle()
        assert all(
            r["outcome"] == "PENDING" for r in load_live_signals(engine.journal.path)
        )
        now[0] = 1261
        restarted = LiveStrategyPublisher(
            tmp_path, clock=lambda: now[0], paused_methods=PAUSED_METHODS
        )
        await restarted.settle()
        assert all(
            r["outcome"] == "LOSS" and r["attempts"] == ["LOSS"] * 4
            for r in load_live_signals(engine.journal.path)
        )

    asyncio.run(run())


def test_new_source_preferences_preserve_all_off(tmp_path):
    store = Subscribers(tmp_path / "users.db")
    assert store.allows_source(1, "triple_agreement")
    for source in ("main", "bb_reentry", "exhaustion"):
        store.set_source(1, source, False)
    assert not store.allows_source(1, "triple_agreement")
    store.set_source(1, "triple_agreement", True)
    assert store.allows_source(1, "triple_agreement")


def test_new_stats_do_not_mix_old_s2_or_shadow(tmp_path):
    from bot import community

    rows = [
        dict(
            id="new",
            strategy="bb_reentry",
            version=LIVE_VERSION,
            entry_at=1020,
            expires_at=1260,
            sent_at=1001,
            created_at=1001,
            seconds=60,
            symbol="A",
            direction="UP",
            outcome="WIN",
            attempts=["WIN"],
        ),
        dict(
            id="old",
            strategy="bb_reentry",
            version="old",
            entry_at=1020,
            expires_at=1260,
            sent_at=1001,
            created_at=1001,
            seconds=60,
            symbol="A",
            direction="UP",
            outcome="LOSS",
            attempts=["LOSS"] * 4,
        ),
    ]
    with (
        patch.object(
            community,
            "snapshots",
            side_effect=lambda s: rows if s == "bb_reentry" else [],
        ),
        patch.object(community, "stats_since", return_value=0),
        patch.object(community, "reset_note", return_value=""),
    ):
        text = community.cycle_dashboard(period="all", timeframe="1")
        archive = community.cycle_dashboard(
            period="all", timeframe="1", scope="archive"
        )
    assert "S2 · 100.0% · ✅ 1 / ❌ 0" in text
    assert "S2 · 0.0% · ✅ 0 / ❌ 1" in archive
    buttons = [
        b.callback_data for row in community.cycle_menu().inline_keyboard for b in row
    ]
    assert any(":exhaustion:" in b for b in buttons)
    assert any(":triple_agreement:" in b for b in buttons)


def test_retired_collector_flushes_but_does_not_scan(tmp_path):
    async def run():
        engine = S5Control(tmp_path, clock=lambda: 1000)
        engine.collect_enabled = False
        engine.flush = AsyncMock()
        with patch.object(
            engine, "candidate_rows", side_effect=AssertionError("retired scan")
        ):
            await engine.tick(None, None)
        engine.flush.assert_awaited_once()

    asyncio.run(run())


def test_stake_model_uses_two_point_five():
    from services.otc_consensus_refinement import money

    assert money(["LOSS"] * 4, 92, 4)[0] == -2537.5
    assert money(["LOSS", "LOSS", "LOSS", "WIN"], 92, 4)[0] == 462.5


def test_retired_s1_keeps_live_candidate_feed(tmp_path):
    from services.otc_bollinger_live import BollingerCycles, CycleJournal

    async def run():
        engine = BollingerCycles(
            CycleJournal(tmp_path / "cycles.db"), publish_enabled=False
        )
        engine.live_candidates.plan = AsyncMock()
        await engine.plan(None, 1, None)
        engine.live_candidates.plan.assert_awaited_once_with(None)

    asyncio.run(run())
