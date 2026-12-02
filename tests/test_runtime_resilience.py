import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from services.otc_edit_retry import EditRetry
from services.otc_session import OTCSession
from services.otc_ml.preview import MLPreview, PreviewJournal
from services.otc_rsi_shadow import RSIShadow
from services.otc_strategies_live import LiveStrategyPublisher, LiveStrategyJournal
from tests.test_otc_four_live_strategies import candidate


def test_edit_backoff_respects_server_delay_and_recovers():
    retry=EditRetry()
    retry.failed(100, TimeoutError())
    assert not retry.ready(104) and retry.ready(105)
    retry.failed(105, TimeoutError())
    assert not retry.ready(114) and retry.ready(115)
    retry.failed(115, SimpleNamespace(retry_after=90))
    assert not retry.ready(204) and retry.ready(205)
    retry.success()
    assert retry.ready(0) and retry.failures==0


def test_history_repairs_continue_after_initial_burst_and_fairly():
    async def run():
        now=[1000.0]
        engine=OTCSession(provider=object(), config=SimpleNamespace(), clock=lambda:now[0])
        engine._repair_history=AsyncMock()
        history={s:[] for s in "ABCDEF"};tasks={}
        with patch("services.otc_session.HISTORY_RECOVERY_ENABLED",True):
            for symbol in history:engine._queue_history_repair(symbol,history,tasks)
            await asyncio.gather(*tasks.values())
            assert engine._repair_history.await_count==5
            now[0]+=60
            for symbol in history:engine._queue_history_repair(symbol,history,tasks)
            assert engine._repair_history.await_count==5
            now[0]+=20
            engine._queue_history_repair("A",history,tasks)
            await asyncio.gather(*tasks.values())
            assert engine._repair_history.await_count==6
            assert engine._repair_history.await_args.args[0]=="F"
            now[0]+=80
            engine._queue_history_repair("F",history,tasks)
            await asyncio.gather(*tasks.values())
            assert engine._repair_history.await_count==7
            assert engine._repair_history.await_args.args[0]=="A"
    asyncio.run(run())


def test_planner_rechecks_during_same_window_not_after_deadline(tmp_path):
    async def run():
        now=[1000.0];seen=[];done=asyncio.Event()
        engine=MLPreview(PreviewJournal(tmp_path/"plans.db"),None,clock=lambda:now[0])
        engine.retry_planning_window=True
        engine.planning_window=(15,20)
        engine.snapshot=({}, {}, {}, None)
        engine.settle_pending=AsyncMock();engine.update_cards=AsyncMock();engine.stop=AsyncMock()
        async def plan(*args):
            seen.append(now[0]);now[0]+=1
            if len(seen)==2:
                now[0]=1006
                done.set()
        engine.plan=plan
        task=asyncio.create_task(engine.run(None,None))
        try:
            await asyncio.wait_for(done.wait(),3)
            await asyncio.sleep(.6)
            assert seen==[1000,1001]
        finally:
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
    asyncio.run(run())


def test_shadow_retries_temporarily_empty_snapshot_without_duplicate(tmp_path):
    async def run():
        now=[1000.0];engine=RSIShadow(tmp_path,clock=lambda:now[0])
        engine.snapshot=({}, {}, {},None)
        row=dict(symbol="A",direction="UP",entry_at=1020,expires_at=1380,
                 cycle_seconds=120,observed_at=1001,version="test",gates={"cycle":True},
                 experiment=dict(strategy="test",cycle_seconds=120))
        engine.candidate_rows=lambda *args: [] if now[0]==1000 else [row]
        session=SimpleNamespace(running=lambda:True,transport="live")
        with patch("services.otc_rsi_shadow.check_data",return_value=None):
            await engine.tick(session,SimpleNamespace(enabled=True))
            now[0]=1001
            await engine.tick(session,SimpleNamespace(enabled=True))
            now[0]=1002
            await engine.tick(session,SimpleNamespace(enabled=True))
        assert len(engine.journal.pending_future(1002))==1
    asyncio.run(run())


def test_failed_card_edit_does_not_process_entire_backlog_or_retry_immediately(tmp_path):
    async def run():
        now=[1001.0];journal=LiveStrategyJournal(tmp_path/"data"/"community-live.db")
        for method in ("bb_reentry","ema_pullback"):
            ident=journal.reserve(candidate(method,"A"),1000)
            journal.sent(ident,1000,1)
        engine=LiveStrategyPublisher(tmp_path,clock=lambda:now[0],journal=journal)
        bot=SimpleNamespace(edit_message_text=AsyncMock(side_effect=TimeoutError))
        await engine.update_owner_cards(bot,1)
        assert bot.edit_message_text.await_count==1
        await engine.update_owner_cards(bot,1)
        assert bot.edit_message_text.await_count==1
        now[0]+=5;bot.edit_message_text.side_effect=None
        await engine.update_owner_cards(bot,1)
        assert bot.edit_message_text.await_count==3
    asyncio.run(run())


def test_deleted_card_does_not_block_other_owner_results(tmp_path):
    async def run():
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import EditMessageText
        journal=LiveStrategyJournal(tmp_path/"data"/"community-live.db")
        for mid,method in enumerate(("bb_reentry","ema_pullback"),1):
            ident=journal.reserve(candidate(method,"A"),1000)
            journal.sent(ident,1000,mid)
        engine=LiveStrategyPublisher(tmp_path,clock=lambda:1001,journal=journal)
        failure=TelegramBadRequest(method=EditMessageText(text="x",chat_id=1,message_id=1),message="message to edit not found")
        bot=SimpleNamespace(edit_message_text=AsyncMock(side_effect=[failure,None]))
        await engine.update_owner_cards(bot,1)
        assert bot.edit_message_text.await_count==2
        await engine.update_owner_cards(bot,1)
        assert bot.edit_message_text.await_count==2
    asyncio.run(run())


def test_rotation_keeps_fourth_attempt_quote_until_endpoint():
    async def run():
        engine=OTCSession(provider=object(),config=SimpleNamespace(),clock=lambda:1000)
        engine.early_observer=SimpleNamespace(observers=[SimpleNamespace(
            sampler=SimpleNamespace(targets={"A":{1020}, "B":{990}}))])
        protected,_=await engine._rotation_activity(1000)
        assert protected=={"A"}
        protected,_=await engine._rotation_activity(1023)
        assert protected==set()
    asyncio.run(run())
