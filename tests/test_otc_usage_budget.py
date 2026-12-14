import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from services.otc_candidate_research import CandidateJournal
from services.otc_data import Plan
from services.otc_session import OTCSession
from services.otc_strategies_live import settlement_prices
from services.otc_validation_report import load


def test_spare_quota_drains_queued_repair_without_another_gap():
    async def run():
        now = [1000]
        plan = Plan("Lite", 7000, 7000, "day", 86400, 1, 1, 5, ("otc",))
        provider = SimpleNamespace(usage=AsyncMock(return_value=plan))
        session = OTCSession(provider=provider, config=SimpleNamespace(), clock=lambda: now[0])
        session._repair_history = AsyncMock()
        await session._read_usage()
        assert session._repair_capacity(now[0]) == 110
        assert session._rotation_interval(now[0]) == 180
        history = {s: [] for s in "ABCDEF"}
        tasks = {}
        for symbol in history:
            session._queue_history_repair(symbol, history, tasks)
        await asyncio.gather(*tasks.values())
        assert session._repair_waiting == {"F"}
        now[0] += 48
        session._queue_history_repair(None, history, tasks)
        await asyncio.gather(*tasks.values())
        assert session._repair_history.await_count == 6
        assert not session._repair_waiting
        assert "0/7000" in session.usage_text()
        assert "03:00" in session.usage_text()
        assert provider.usage.await_count == 1
        now[0] = 86401
        assert session._repair_capacity(now[0]) == 50
        assert "0/7000" not in session.usage_text()

    with patch("services.otc_session.HISTORY_RECOVERY_ENABLED", True):
        asyncio.run(run())


def test_low_budget_disables_boost_and_reserve_blocks_fetch():
    async def run():
        plan = Plan("Lite", 100, 7000, "day", 86400, 1, 1, 5, ("otc",))
        provider = SimpleNamespace(usage=AsyncMock(return_value=plan), candles=AsyncMock())
        session = OTCSession(provider=provider, config=SimpleNamespace(), clock=lambda: 1200)
        await session._repair_history("A", {"A": []})
        assert session._repair_capacity(1200) == 50
        assert session._rotation_interval(1200) == 300
        provider.candles.assert_not_awaited()

    asyncio.run(run())


def test_settlement_only_reads_valid_samples_in_requested_windows(tmp_path):
    source = CandidateJournal(tmp_path / "candidates.db")
    source.samples([
        ("A", 60, 60, 60, 2), ("A", 120, 120, 122, 3),
        ("A", 180, 179, 180, 4), ("A", 240, 240, 243, 5),
        ("A", 300, 300, 300, 6), ("A", 360, 360, 360, 7),
        ("B", 120, 120, 120, 1),
    ])
    rows = [dict(symbol="A", entry_at=120, expires_at=300)]
    for now in (121, 299, 361):
        _, reference = load(source.path, 120, now)
        assert settlement_prices(source.path, rows, now) == {
            k: v for k, v in reference.items() if k[0] == "A" and k[1] <= 300
        }
