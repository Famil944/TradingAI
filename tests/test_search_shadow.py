import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from services.otc_candidate_research import CandidateJournal
from services.otc_market import Asset
from services.otc_search_shadow import Search, next_symbol, opportunities, report
from services.otc_strategies_live import LiveStrategyPublisher, load_live_signals
from services.otc_strategy import Candle
from tests.test_selected_portfolio import candidate


def test_after_win_is_not_delivered_and_counts_only_known_previous_wins(tmp_path):
    async def run():
        now = [1001]
        source = CandidateJournal(tmp_path / "data/community-cycles.db")
        pub = LiveStrategyPublisher(tmp_path, clock=lambda: now[0])
        pub.search = Search(tmp_path, clock=lambda: now[0])
        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=7))
        )
        source.record([candidate("bb_reentry")])
        await pub.publish(bot, 1)
        assert pub.search.wake == 1001
        source.samples(
            [("AUDCAD_otc", 1020, 1020, 1020, 1), ("AUDCAD_otc", 1080, 1080, 1080, 2)]
        )
        now[0] = 1081
        await pub.settle()
        assert pub.search.wake == 1081
        now[0] = 1121
        source.record(
            [
                candidate(
                    "bb_reentry",
                    symbol="OTHER",
                    entry_at=1140,
                    expires_at=1380,
                    observed_at=1120,
                )
            ]
        )
        await pub.publish(bot, 1)
        await pub.publish(bot, 1)
        assert pub.search.wake == 1081
        bot.send_message.assert_awaited_once()
        assert len(load_live_signals(pub.journal.path)) == 1
        source.samples(
            [("OTHER", t, t, t, 100 - i) for i, t in enumerate(range(1140, 1381, 60))]
        )
        text = report(tmp_path, 1400)
        assert "S2 · 0.0% · ✅0 ❌1" in text
        assert "S2 · 100.0% · ✅1 ❌0" in text

    asyncio.run(run())


def test_scanner_never_uses_unclosed_bars_or_extra_votes():
    bars = [Candle(t, 1, 1, 1, 1) for t in range(0, 36120, 60)]
    votes = dict(S1="UP", S2="UP", S5="UP")
    with patch(
        "services.otc_search_shadow.votes_for", return_value=({}, votes)
    ) as mocked:
        assert opportunities(bars, 36060)["triple_agreement"] == "UP"
        assert mocked.call_args.args[0][-1].time == 35940
        votes["S3"] = "UP"
        assert "triple_agreement" not in opportunities(bars, 36060)
        assert opportunities(bars[2:], 36060) is None


def test_budget_and_external_settlement(tmp_path):
    async def run():
        now = [36007]
        engine = Search(tmp_path, clock=lambda: now[0])
        plan = SimpleNamespace(remaining=300, per="day", resets=86400)
        api = SimpleNamespace(
            usage=AsyncMock(return_value=plan),
            candles=AsyncMock(return_value=[]),
            closed_symbols=set(),
        )
        session = SimpleNamespace(
            running=lambda: True,
            transport="live",
            last_tick=36006,
            active_symbols=("A",),
            provider=SimpleNamespace(
                catalogue={s: Asset(s, True, True, 92, None, s, 36005) for s in "ABC"},
                closed_symbols=set(),
            ),
            config=SimpleNamespace(
                catalogue_refresh_seconds=45, pair_rotation_quota_reserve=100
            ),
        )
        await engine.step(session, api)
        api.candles.assert_not_awaited()
        plan.remaining = 6000
        with patch(
            "services.otc_search_shadow.opportunities",
            return_value={"exhaustion": "UP"},
        ):
            await engine.step(session, api)
            await engine.step(session, api)
        api.candles.assert_awaited_once_with("B", 36007)
        restarted = Search(tmp_path, clock=lambda: now[0])
        assert (
            next_symbol(
                session.provider.catalogue.values(),
                session.active_symbols,
                set(),
                restarted.seen,
                36008,
            ).symbol
            == "C"
        )
        now[0] = 36067
        session.last_tick = 36066
        session.provider.catalogue["C"] = Asset("C", True, True, 92, None, "C", 36065)
        await restarted.step(session, api)
        assert api.candles.await_count == 1
        restarted.wake = 36042
        await restarted.step(session, api)
        await restarted.step(session, api)
        assert api.candles.await_count == 2
        api.candles.assert_awaited_with("C", 36067)
        now[0] = 36367
        session.last_tick = 36366
        api.candles.return_value = [
            Candle(36060 + i * 60, p, p, p, p) for i, p in enumerate([8, 7, 6, 5, 6])
        ]
        await restarted.step(session, api)
        assert "S5 · 100.0% · ✅1 ❌0" in report(tmp_path, now[0])
        assert not (tmp_path / "data/community-live.db").exists()
        for i in range(39):
            assert restarted.charge(now[0], "C", "scan")
        assert not restarted.charge(now[0], "C", "scan")
        assert restarted.charge(now[0], "C", "watch")
        assert not restarted.charge(now[0], "C", "watch")
        assert restarted.charge(now[0], "C", "result")
        assert restarted.charge(now[0], "C", "result")
        assert not restarted.charge(now[0], "C", "result")

    asyncio.run(run())


def test_recheck_beats_wake_and_only_counts_triple(tmp_path):
    import sqlite3

    from services.otc_rebound_report import report as lab_report

    async def run():
        now = [36007]
        engine = Search(tmp_path, clock=lambda: now[0])
        api = SimpleNamespace(
            usage=AsyncMock(
                return_value=SimpleNamespace(remaining=6000, per="day", resets=86400)
            ),
            candles=AsyncMock(return_value=[]),
            closed_symbols=set(),
        )
        session = SimpleNamespace(
            running=lambda: True,
            transport="live",
            last_tick=36006,
            active_symbols=("A",),
            provider=SimpleNamespace(catalogue={}, closed_symbols=set()),
            config=SimpleNamespace(
                catalogue_refresh_seconds=45, pair_rotation_quota_reserve=100
            ),
        )
        with (
            patch(
                "services.otc_search_shadow.opportunities",
                side_effect=[
                    {},
                    {"bb_reentry": "UP", "triple_agreement": "UP", "exhaustion": "UP"},
                    {},
                ],
            ),
            patch("services.otc_search_shadow.watch", return_value="UP"),
        ):
            for t in (36007, 36067, 36127):
                if t == 36067:
                    engine.wake = 36042
                now[0] = t
                session.last_tick = t - 1
                session.provider.catalogue = {
                    s: Asset(s, True, True, 92, None, s, t - 1) for s in "ABC"
                }
                await engine.step(session, api)
        assert [x.args[0] for x in api.candles.await_args_list] == ["B", "B", "C"]
        with sqlite3.connect(engine.path) as db:
            assert db.execute("select strategy,entry_at from trials").fetchall() == [
                ("triple_agreement", 36120)
            ]
        engine.settle(
            "B", [Candle(t, v, v, v, v) for t, v in [(36120, 1), (36180, 2)]], 36500
        )
        assert "✅1 ❌0" in lab_report(tmp_path, 36500)
        assert not (tmp_path / "data/community-live.db").exists()

    asyncio.run(run())


def test_followup_after_settlement_respects_deadline_and_records_miss(tmp_path):
    from services.otc_rebound_report import report as lab_report

    async def run():
        now = [35000]
        engine = Search(tmp_path, clock=lambda: now[0])
        api = SimpleNamespace(
            usage=AsyncMock(
                return_value=SimpleNamespace(remaining=6000, per="day", resets=86400)
            ),
            candles=AsyncMock(return_value=[]),
            closed_symbols=set(),
        )
        session = SimpleNamespace(
            running=lambda: True,
            transport="live",
            last_tick=36006,
            active_symbols=("A",),
            provider=SimpleNamespace(catalogue={}, closed_symbols=set()),
            config=SimpleNamespace(
                catalogue_refresh_seconds=45, pair_rotation_quota_reserve=100
            ),
        )
        with patch(
            "services.otc_search_shadow.opportunities",
            return_value={"triple_agreement": "DOWN"},
        ):
            for t in (36007, 36127):
                now[0] = t
                session.last_tick = t - 1
                session.provider.catalogue = {
                    "B": Asset("B", True, True, 92, None, "B", t - 1)
                }
                engine.save("outside", t - 7, "B", {}, t - 53, prediction="UP")
                engine.save("outside", t - 367, "C", {"exhaustion": "UP"}, t - 420)
                if t == 36127:

                    def delayed(*args):
                        now[0] += 23
                        return []

                    api.candles.side_effect = delayed
                await engine.step(session, api)
        assert [x.args[0] for x in api.candles.await_args_list] == ["C", "B", "C"]
        msg = lab_report(tmp_path, 36200)
        assert "проверено 1/2 · совпало 0" in msg
        assert "окно или поток 1" in msg

    asyncio.run(run())
