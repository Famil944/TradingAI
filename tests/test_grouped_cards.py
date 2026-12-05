import asyncio
from types import SimpleNamespace

import pytest

from services.otc_consensus_research import lag_bucket, report
from services.otc_grouped_cards import (
    GroupedCards,
    late_card,
    send_card,
    unique_entries,
    update_card,
)


def signal(method="bollinger_live", **changes):
    return dict(
        dict(
            id=method,
            origin="main" if method == "bollinger_live" else "live",
            strategy=method,
            symbol="Tesla OTC",
            direction="UP",
            seconds=60,
            entry_at=9060,
            expires_at=9300,
            outcome="PENDING",
            attempts=[],
        ),
        **changes,
    )


class Bot:
    def __init__(self, path):
        self.signal_cards = GroupedCards(path)
        self.sent = []
        self.edits = []

    async def send_message(self, chat, text, **kwargs):
        self.sent.append((chat, text))
        await asyncio.sleep(0)
        return SimpleNamespace(message_id=len(self.sent))

    async def edit_message_text(self, text, **kwargs):
        self.edits.append((kwargs["chat_id"], kwargs["message_id"], text))


def test_concurrent_methods_one_card_restart_and_results(tmp_path):
    async def run():
        bot = Bot(tmp_path / "cards.db")
        rows = [signal(m) for m in ["bollinger_live", "bb_reentry", "exhaustion"]]
        messages = await asyncio.gather(
            *(send_card(bot, 1, r, "fallback") for r in rows)
        )
        assert len(bot.sent) == 1 and {m.message_id for m in messages} == {1}
        assert "Подтвердили: S1, S2, S5" in bot.edits[-1][2]
        bot.signal_cards = GroupedCards(tmp_path / "cards.db")
        for r in rows:
            await update_card(
                bot, 1, 1, dict(r, outcome="WIN", attempts=["LOSS", "WIN"]), "fallback"
            )
        assert "Результат: ✅ WIN" in bot.edits[-1][2]
        assert "Подтвердили: S1, S2, S5" in bot.edits[-1][2]
        # A conflicting settlement is explicit, never silently counted as a win.
        await update_card(
            bot, 1, 1, dict(rows[0], outcome="LOSS", attempts=["LOSS"] * 4), "fallback"
        )
        assert "UNKNOWN" in bot.edits[-1][2] and "S1: LOSS" in bot.edits[-1][2]

    asyncio.run(run())


def test_chat_preferences_and_different_entries_stay_separate(tmp_path):
    async def run():
        bot = Bot(tmp_path / "cards.db")
        # Only eligible rows reach this layer; other users' sources never leak.
        await send_card(bot, 1, signal(), "fallback")
        await send_card(bot, 2, signal("exhaustion"), "fallback")
        assert "S1" not in bot.sent[1][1] and "S5" in bot.sent[1][1]
        await send_card(bot, 1, signal("bb_reentry", direction="DOWN"), "fallback")
        await send_card(bot, 1, signal("ema_pullback", expires_at=9360), "fallback")
        assert len(bot.sent) == 4

    asyncio.run(run())


def test_uncertain_send_never_retried_after_restart(tmp_path):
    async def run():
        bot = Bot(tmp_path / "cards.db")

        async def fail(*args, **kwargs):
            raise TimeoutError("unknown delivery")

        bot.send_message = fail
        with pytest.raises(TimeoutError):
            await send_card(bot, 1, signal(), "fallback")
        bot.signal_cards = GroupedCards(tmp_path / "cards.db")
        with pytest.raises(RuntimeError, match="Unconfirmed"):
            await send_card(bot, 1, signal("exhaustion"), "fallback")

    asyncio.run(run())


def test_late_join_does_not_cancel_existing_signal(tmp_path):
    async def run():
        bot = Bot(tmp_path / "cards.db")
        await send_card(bot, 1, signal(), "fallback")
        await send_card(bot, 1, signal("exhaustion"), "fallback")
        await late_card(bot, 1, 1, signal("exhaustion"), "DO NOT ENTER")
        assert "S1" in bot.edits[-1][2] and "S5" not in bot.edits[-1][2]
        assert "DO NOT ENTER" not in bot.edits[-1][2]

    asyncio.run(run())


def test_unique_statistics_preserve_disagreement_and_cycle_length():
    rows = [
        signal(outcome="WIN", attempts=["WIN"]),
        signal("exhaustion", outcome="LOSS", attempts=["LOSS"] * 4),
    ]
    merged = unique_entries(rows)
    assert len(merged) == 1 and merged[0]["outcome"] == "UNKNOWN"
    assert merged[0]["attempts"] == []
    assert len(unique_entries(rows + [signal(expires_at=9240)])) == 2


def test_lag_direction_missing_data_and_empty_report(tmp_path):
    row = signal(entry_lag=dict(scale=2, reference_close=100))
    assert lag_bucket(row, 103) == "Ушла больше 1 диапазона"
    assert lag_bucket(dict(row, direction="DOWN"), 103) == "Цена не ушла по прогнозу"
    assert lag_bucket(signal(), 103) == "Нет данных о запаздывании"
    assert "Входов: 0" in report(tmp_path, now=10000)


def test_relay_respects_preferences_with_grouping(tmp_path):
    from services.otc_subscribers import SubscriberRelay, Subscribers

    async def run():
        store = Subscribers(tmp_path / "users.db")
        store.request(42, now=9000)
        store.grant(42, now=9000)
        store.set_source(42, "bb_reentry", False)
        relay = SubscriberRelay(tmp_path, store=store, clock=lambda: 9041)
        bot = Bot(tmp_path / "cards.db")
        rows = [
            signal(m, sent_at=9040, created_at=9040)
            for m in ("bollinger_live", "bb_reentry", "exhaustion")
        ]
        await asyncio.gather(*(relay.publish_now(bot, r) for r in rows))
        assert len(bot.sent) == 1
        assert "Подтвердили: S1, S5" in bot.edits[-1][2]
        assert store.delivered(42, "bb_reentry") is None
        assert (
            store.delivered(42, "bollinger_live")[0]
            == store.delivered(42, "exhaustion")[0]
        )

    asyncio.run(run())


def test_combination_report_counts_same_entry_once(tmp_path, monkeypatch):
    from services import otc_consensus_research as research

    rows = [
        dict(
            signal(m), experiment={"strategy": s}, supporters=["S1", "S5"], opponents=[]
        )
        for m, s in [("bollinger_live", "S1"), ("exhaustion", "S5")]
    ]
    monkeypatch.setattr(research, "load_evidence", lambda *a: (rows, {}, set()))
    monkeypatch.setattr(
        research, "evaluate_cycle", lambda *a, **k: (["WIN"], [], "WIN")
    )
    text = report(tmp_path, now=10000)
    assert "Входов: 1" in text and "S1+S5 · 1" in text
