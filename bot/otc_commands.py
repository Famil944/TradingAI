"""Owner-only Telegram menu and callbacks."""

import asyncio
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import BaseMiddleware, F, Router, types
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from config.settings import ROOT, settings
from services.otc_cycles import format_cycles, read_stats
from services.otc_evaluation import compact_stats
from services.otc_live_policy import SCHEDULE_NOTICE
from services.otc_market import ACTIVE_TIMEFRAMES as TIMEFRAMES
from services.otc_signal_report import read_journal
from services.otc_signal_report import report as signal_quality_report

router = Router()
service = None
choices = {}
wallet_edits = {}
STATS_EPOCH = ROOT / "data" / "signal-stats-epoch.txt"
SHADOW_STATS_EPOCH = ROOT / "data" / "shadow-stats-epoch.txt"
SOURCES = (
    ("Основной", "main_ready"),
    ("Без чрезмерного движения M5", "main_broad"),
)


def stats_epoch():
    try:
        return float(STATS_EPOCH.read_text(encoding="ascii"))
    except FileNotFoundError:
        return 0.0


def shadow_stats_epoch():
    try:
        return max(stats_epoch(), float(SHADOW_STATS_EPOCH.read_text(encoding="ascii")))
    except FileNotFoundError:
        return stats_epoch()


class OwnerOnly(BaseMiddleware):
    async def __call__(self, handler, event, data):
        message = event.message if isinstance(event, types.CallbackQuery) else event
        user = event.from_user
        permitted = (
            isinstance(message, types.Message)
            and user is not None
            and message.chat.type == "private"
            and allowed(message.chat.id)
            and user.id == settings.admin_chat_id
        )
        if not permitted:
            if isinstance(event, types.CallbackQuery):
                await event.answer("Нет доступа", show_alert=True)
            elif isinstance(event, types.Message):
                await event.answer(
                    "Команды управления доступны только владельцу. "
                    "Подписчики могут смотреть /signal_stats и писать /suggest.",
                    parse_mode=None,
                )
            return
        return await handler(event, data)


router.message.outer_middleware(OwnerOnly())
router.callback_query.outer_middleware(OwnerOnly())


def allowed(chat_id):
    return settings.admin_chat_id > 0 and chat_id == settings.admin_chat_id


def research_rows():
    return [
        [InlineKeyboardButton(text="🧪 Лаборатория", callback_data="otc:lab:S2")],
        [InlineKeyboardButton(text="🧪 S5 · дивергенция RSI", callback_data="otc:s5divergence")],
        [InlineKeyboardButton(text="🧪 S2 · дивергенция RSI", callback_data="otc:s2divergence")],
    ]


def archive_rows():
    entries = [("Согласование", "consensusquality"), ("Сочетания", "combinations"),
               ("Запаздывание", "entrylag"), ("Выбор пары", "pairselection"),
               ("S5 / S4 / пауза", "selective"), ("Ложный пробой", "falsebreak"),
               ("CHOP / Squeeze", "squeezequality"), ("Качество", "quality"),
               ("ADX/DMI", "dmiquality"), ("Сравнение 4/5", "fivequality"),
               ("Улучшения", "refinement"), ("Перед перекрытиями", "repeatchecks"),
               ("Отмена перекрытий", "structureexit")]
    return [[InlineKeyboardButton(text=label, callback_data=f"otc:{action}:all:all")]
            for label, action in entries] + [[InlineKeyboardButton(text="◀ Меню", callback_data="c:home")]]


def menu(chat_id, expanded=False):
    if service and getattr(getattr(service, "config", None), "cycles_only", False):
        selected = choices.get(chat_id, TIMEFRAMES)
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=("✅ " if selected == value else "") + label,
                        callback_data="otc:tf:" + key,
                    )
                    for key, label, value in (
                        ("1", "M1", (60,)),
                    )
                ],
                [
                    InlineKeyboardButton(text="Запустить", callback_data="otc:start:0"),
                    InlineKeyboardButton(text="Остановить", callback_data="otc:stop"),
                ],
                [InlineKeyboardButton(text="📊 Статистика основы", callback_data="c:cycles:all:today:1:global")],
                [InlineKeyboardButton(text="👥 Пользователи", callback_data="c:users"),
                 InlineKeyboardButton(text="💡 Предложения", callback_data="c:queue")],
                *research_rows(),
                *([[InlineKeyboardButton(text="📁 Архив тестов", callback_data="otc:researcharchive")]] if expanded else []),
                [InlineKeyboardButton(text="📢 Объявления и опросы", callback_data="a:menu")],
                [InlineKeyboardButton(text="⚙️ Дополнительно", callback_data="otc:more"),
                 InlineKeyboardButton(text="🔄 Обновить", callback_data="otc:panel:show")],
            ]
        )
    chosen = choices.get(chat_id, TIMEFRAMES)
    duration = (
        getattr(service, "session_minutes", None)
        if service and service.running()
        else None
    )
    buttons = []
    for key, label, value in [
        ("1", "M1", (60,)),
    ]:
        buttons.append(
            InlineKeyboardButton(
                text=("✅ " if chosen == value else "") + label,
                callback_data=f"otc:tf:{key}",
            )
        )
    rows = [buttons]
    for pair in [
        [(30, "30 минут"), (60, "1 час")],
        [(120, "2 часа"), (240, "4 часа")],
        [(480, "8 часов"), (0, "До остановки")],
    ]:
        rows.append(
            [
                InlineKeyboardButton(
                    text=("✅ " if duration == value else "") + label,
                    callback_data=f"otc:start:{value}",
                )
                for value, label in pair
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(text="Остановить", callback_data="otc:stop"),
            InlineKeyboardButton(
                text="▴ Скрыть ботов" if expanded else "▾ Боты",
                callback_data="otc:panel:hide" if expanded else "otc:panel:show",
            ),
        ]
    )
    # One compact owner navigation row; no subscriber preference controls here.
    rows.append([
        InlineKeyboardButton(text="📊 Стратегии", callback_data="c:sources"),
        InlineKeyboardButton(text="👥 Пользователи", callback_data="c:users"),
        InlineKeyboardButton(text="💡 Предложения", callback_data="c:queue"),
    ])
    rows.extend(research_rows())
    if expanded:
        rows.append([InlineKeyboardButton(text="📁 Архив тестов", callback_data="otc:researcharchive")])
    rows.append([InlineKeyboardButton(text="📢 Объявления и опросы", callback_data="a:menu")])
    if expanded:
        rows.append(
            [
                InlineKeyboardButton(
                    text="Строгий M5 · WR", callback_data="otc:primarystats:5:all"
                ),
                InlineKeyboardButton(
                    text="Без чрезмерного движения · WR",
                    callback_data="otc:broadstats:5:all",
                ),
            ]
        )
        rows.append(
            [InlineKeyboardButton(text="Groq recovery", callback_data="otc:groqrecovery")]
        )
        rows.append(
            [InlineKeyboardButton(text="Обновить", callback_data="otc:panel:show")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def strategy_status(current):
    if current and getattr(getattr(current, "config", None), "cycles_only", False):
        running = bool(current.running() and current.phase == "поток активен")
        preview = getattr(current, "cycle_preview", None)
        text = (
            "🟢" if running and preview and preview.enabled else "🔴"
        ) + " Тройное согласование + S2 + S5"
        text += "\nM1 · 4 попытки всего · после WIN остановиться"
        text += "\n" + SCHEDULE_NOTICE
        recovery = getattr(current, "unknown_recovery", None)
        if recovery is not None:
            status = (
                recovery.groq.status()
                if recovery.groq is not None
                else "Groq recovery · без API-ключа"
            )
            text += (
                f"\n🟣 Recovery · восстановлено за проход {recovery.last_recovered}"
                f" · осталось символов {recovery.last_pending}\n{status}"
            )
            if getattr(recovery, "paused_for_signals", False):
                text += "\n⏸ Исторический UNKNOWN: пауза ради новых сигналов"
        return text
    streaming = bool(current and current.running() and current.phase == "поток активен")
    active = {
        "Основной": streaming,
        "Без чрезмерного движения M5": bool(
            streaming
            and getattr(current, "main_broad", None)
            and current.main_broad.enabled
        ),
    }
    since, now = stats_epoch(), time.time()
    lines = ["После сброса статистики · только отправленные сигналы"]
    for label, attr in SOURCES:
        preview = getattr(current, attr, None)
        records = read_journal(preview.journal, since, now) if preview else []
        count = len(records)
        wins = sum(r["outcome"] == "WIN" for r in records)
        losses = sum(r["outcome"] == "LOSS" for r in records)
        rate = f"{100 * wins / (wins + losses):.1f}%" if wins + losses else "—"
        detail = ""
        lines.append(
            f"{'🟢' if active[label] else '🔴'} {label} · {count} · WIN {wins} / LOSS {losses} · {rate}{detail}"
        )
    return "\n".join(lines)


def wallet_menu():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Изменить баланс", callback_data="otc:wallet:balance"
                ),
                InlineKeyboardButton(text="Ставки", callback_data="otc:wallet:stakes"),
                InlineKeyboardButton(
                    text="Выплата %", callback_data="otc:wallet:payout"
                ),
            ],
            [
                InlineKeyboardButton(text="Обновить", callback_data="otc:wallet:show"),
                InlineKeyboardButton(text="Меню", callback_data="otc:panel:hide"),
            ],
        ]
    )


@router.message(Command("virtual"))
async def menu_response(message, edit, text, **kwargs):
    if edit:
        from bot.community import render_menu
        await render_menu(message, text, **kwargs)
    else:
        await message.answer(text, **kwargs)


async def virtual_account(message: types.Message, *, edit=False):
    if not service or not hasattr(service, "cycle_preview"):
        await menu_response(message, edit,"Виртуальный счёт ещё не запущен.")
        return
    text = await asyncio.to_thread(service.cycle_preview.wallet.text)
    await menu_response(message, edit,text, reply_markup=wallet_menu(), parse_mode=None)


@router.message(
    F.text,
    lambda message: (
        message.chat.id in wallet_edits and not message.text.startswith("/")
    ),
)
async def edit_virtual_account(message: types.Message):
    kind = wallet_edits.get(message.chat.id)
    if message.text.strip().lower() in ("отмена", "cancel"):
        wallet_edits.pop(message.chat.id, None)
        await virtual_account(message)
        return
    try:
        await asyncio.to_thread(
            service.cycle_preview.wallet.change, kind, message.text.strip()
        )
    except ValueError as exc:
        await message.answer(
            str(exc) + "\nДля отмены напишите «отмена».", parse_mode=None
        )
        return
    wallet_edits.pop(message.chat.id, None)
    await virtual_account(message)


MENU_TITLE = "TradingAI · OTC"


def panel_text():
    running = bool(service and service.running())
    lines = ["TradingAI · 🟢 Работает" if running else "TradingAI · ⏸ Остановлен"]
    last_tick = getattr(service, "last_tick", None)
    age = time.time() - last_tick if last_tick is not None else None
    lines.append(f"Котировки: {age:.0f} с назад" if age is not None and age >= 0 else "Котировки: нет данных")
    frames = getattr(service, "timeframes", ()) if running else choices.get(settings.admin_chat_id, TIMEFRAMES)
    lines.append("Экспирации: " + (", ".join(f"M{x // 60}" for x in frames) or "не выбраны"))
    if running and hasattr(service, "usage_text"):
        usage = service.usage_text()
        if usage:
            lines.append(usage)
    relay = getattr(getattr(service, "cycle_preview", None), "subscriber_relay", None)
    if relay is not None:
        counts = relay.store.dashboard_counts()
        lines.append(f"👥 {counts['active']} · ▶️ {counts['sessions']} · 📨 {counts['pending']}")
    return "\n".join(lines)


@router.message(Command("otc"))
async def show_menu(message: types.Message):
    await message.answer(await asyncio.to_thread(panel_text), reply_markup=menu(message.chat.id), parse_mode=None)


@router.message(Command("otc_status"))
async def status(message: types.Message):
    indicators = await asyncio.to_thread(strategy_status, service)
    await message.answer(
        MENU_TITLE + "\n\n" + indicators, reply_markup=menu(message.chat.id, True)
    )


@router.message(Command("otc_stop"))
async def stop(message: types.Message):
    service.user_stopped = True
    (ROOT / "data" / "observer.stop").parent.mkdir(parents=True, exist_ok=True)
    (ROOT / "data" / "observer.stop").touch()
    stopped = await service.stop()
    await message.answer(
        ("OTC остановлен." if stopped else "OTC уже остановлен.")
        + " Будущие планы отменены; начавшиеся учитываются."
    )


@router.message(Command("otc_quality"))
async def quality(message: types.Message):
    now = datetime.now(ZoneInfo("Europe/Moscow"))
    since = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if service and getattr(getattr(service, "config", None), "cycles_only", False):
        from services.otc_cycle_report import format_report, report

        data = await asyncio.to_thread(
            report,
            ROOT / "data",
            max(since.timestamp(), stats_epoch()),
            now.timestamp(),
        )
        text = format_report(data)
        for offset in range(0, len(text), 3500):
            await message.answer(text[offset : offset + 3500], parse_mode=None)
        return
    journals = {}
    for label, attr in (
        ("Основной", "main_ready"),
        ("Без чрезмерного движения M5", "main_broad"),
    ):
        preview = getattr(service, attr, None)
        if preview:
            journals[label] = preview.journal
    if not journals:
        await message.answer("Журналы сигналов недоступны.")
        return
    lines = await asyncio.to_thread(
        signal_quality_report,
        journals,
        max(since.timestamp(), stats_epoch()),
        now.timestamp(),
    )
    chunk = ""
    for line in lines:
        if len(chunk) + len(line) + 1 > 3500:
            await message.answer(chunk, parse_mode=None)
            chunk = ""
        chunk += line + "\n"
    if chunk:
        await message.answer(chunk, parse_mode=None)


@router.message(Command("otc_research"))
async def research_quality(message: types.Message):
    from services.otc_candidate_report import format_report, report

    args = (message.text or "").split()
    period = args[1] if len(args) > 1 else "7d"
    periods = {"24h": 86400, "7d": 604800, "30d": 2592000, "all": None}
    if period not in periods:
        await message.answer("Период: 24h, 7d, 30d или all.")
        return
    now = time.time()
    since = now - periods[period] if periods[period] else 0
    if service and getattr(getattr(service, "config", None), "cycles_only", False):
        from services.otc_community_cycles import report as cycle_report
        from services.otc_community_cycles import text_report

        data = await asyncio.to_thread(
            cycle_report,
            ROOT / "data/community-cycles.db",
            max(since, shadow_stats_epoch()),
            now,
        )
        for seconds in (60, 120, 300, 900):
            await message.answer(text_report(data, seconds), parse_mode=None)
        return
    data = await asyncio.to_thread(
        report,
        ROOT / "data/ready-candidates.db",
        ROOT / "data/market-history.db",
        since,
        now,
    )
    text = format_report(data)
    from services.otc_shadow_report import format_report as format_variants
    from services.otc_shadow_report import report as variants_report

    variants = await asyncio.to_thread(
        variants_report,
        ROOT / "data/ready-candidates.db",
        max(since, shadow_stats_epoch()),
        now,
    )
    text += "\n\n" + format_variants(variants)
    for offset in range(0, len(text), 3500):
        await message.answer(text[offset : offset + 3500], parse_mode=None)


@router.message(Command("otc_stats"))
async def stats(message: types.Message):
    if service and getattr(getattr(service, "config", None), "cycles_only", False):
        text = await asyncio.to_thread(
            service.cycle_preview.journal.stats, None, stats_epoch()
        )
        await message.answer(text, reply_markup=menu(message.chat.id), parse_mode=None)
        return
    args = (message.text or "").split()
    period = args[1] if len(args) > 1 else "all"
    durations = {"24h": 86400, "7d": 604800, "30d": 2592000, "all": None}
    if period not in durations:
        await message.answer("Используйте /otc_stats [24h|7d|30d|all]")
        return
    await message.answer("Выбери экспирацию:", reply_markup=stats_menu(period))


async def send_confirmations(message, period="all"):
    from services.otc_confirmation_report import format_report, read_records

    durations = {"24h": 86400, "7d": 604800, "30d": 2592000, "all": None}
    if period not in durations:
        await message.answer("Используйте /otc_confirmations [24h|7d|30d|all]")
        return
    since = time.time() - durations[period] if durations[period] else 0
    records = await asyncio.to_thread(read_records, ROOT / "data", since)
    text = await asyncio.to_thread(format_report, records)
    # Reports can grow with strategy versions; keep Telegram messages bounded.
    chunk = ""
    for line in text.splitlines():
        if len(chunk) + len(line) + 1 > 3500:
            await message.answer(chunk)
            chunk = ""
        chunk += line + "\n"
    if chunk:
        await message.answer(chunk)


@router.message(Command("otc_confirmations"))
async def confirmations(message: types.Message):
    args = (message.text or "").split()
    await send_confirmations(message, args[1] if len(args) > 1 else "all")


def stats_menu(period="all", cycles=False):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"M{m}",
                    callback_data=f"otc:{'cycles' if cycles else 'stats'}:{m}:{period}",
                )
                for m in ((1, 5, 15) if cycles else (1, 2, 3, 5, 15))
            ],
            *(
                []
                if cycles
                else [
                    [
                        InlineKeyboardButton(
                            text="Все экспирации",
                            callback_data=f"otc:stats:all:{period}",
                        )
                    ]
                ]
            ),
            [
                InlineKeyboardButton(
                    text="Отдельные сигналы"
                    if cycles
                    else "Циклы ×4 · архив условных"
                    if settings.primary_mode == "ready"
                    else "Циклы ×4 · виртуально",
                    callback_data=f"otc:{'stats' if cycles else 'cycles'}:1:{period}",
                )
            ],
        ]
    )


async def early_report(message: types.Message, *, edit=False):
    from services.otc_early_lead import comparison, format_compact_report

    path = ROOT / "data" / "early-lead-30-40.db"
    if not path.is_file():
        await menu_response(message, edit,
            "⚖️ Сравнение · 7 дней\nПока нет данных фонового теста.",
            parse_mode=None,
        )
        return
    try:
        groups = await asyncio.to_thread(
            comparison, ROOT, time.time() - 7 * 86400
        )
        await menu_response(message, edit, format_compact_report(groups),
                            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                                [InlineKeyboardButton(text="🔄 Обновить", callback_data="otc:earlyreport"),
                                 InlineKeyboardButton(text="◀ Меню", callback_data="c:home")]]), parse_mode=None)
    except Exception as exc:
        await menu_response(message, edit,
            "🧪 Не удалось прочитать фоновую статистику: "
            + type(exc).__name__, parse_mode=None,
        )


def early_winrate_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="7 дней", callback_data="otc:earlywr:7"),
            InlineKeyboardButton(text="Всё время", callback_data="otc:earlywr:all"),
        ],
        [
            InlineKeyboardButton(text="⚖️ Сравнить с основным", callback_data="otc:earlyreport"),
            InlineKeyboardButton(text="◀ В меню", callback_data="otc:panel:show"),
        ],
    ])


async def early_winrate_report(message: types.Message, days=7, *, edit=False):
    from services.otc_early_lead import early_winrate, format_early_winrate

    path = ROOT / "data" / "early-lead-30-40.db"
    if not path.is_file():
        await menu_response(message, edit,
            "🧪 Фоновый винрейт пока пуст. "
            "Включи OTC_EARLY_SHADOW_ENABLED=true на своём устройстве, "
            "перезапусти бота и запусти обычный OTC-сеанс. "
            "Основной винрейт не изменится.",
            reply_markup=early_winrate_keyboard(), parse_mode=None,
        )
        return
    try:
        since = time.time() - days * 86400 if days is not None else 0
        stats = await asyncio.to_thread(early_winrate, ROOT, since)
        await menu_response(message, edit,
            format_early_winrate(
                stats, period=(f"{days} дней" if days is not None else "всё время")
            ),
            reply_markup=early_winrate_keyboard(), parse_mode=None,
        )
    except Exception as exc:
        await menu_response(message, edit,
            "🧪 Не удалось прочитать отдельный фоновый винрейт: "
            + type(exc).__name__, parse_mode=None,
        )


@router.message(Command("shadow_winrate"))
async def shadow_winrate_command(message: types.Message):
    await early_winrate_report(message)


@router.message(Command("lead_compare"))
async def lead_compare_command(message: types.Message):
    await early_report(message)


@router.message(Command("otc_diagnostics"))
async def diagnostics(message: types.Message):
    # No API call: inspecting diagnostics must not consume the account quota.
    await message.answer(
        service.status()
        + ("\n" + service.ml_runtime.status() if hasattr(service, "ml_runtime") else "")
        + "\n\nOTCharts SDK 0.7.0; Pocket Option venue otc; время UTC+2 преобразуется в UTC. "
        "OTCharts передаёт названия, текущие выплаты и статус открытия. Время изменения выплаты API не передаёт; время получения хранится отдельно. "
        "В тестовом режиме эти неизвестные данные не блокируют сигнал; он получает явную пометку. "
        "Строгий режим требует подтверждения. Без live-потока тест использует редкие снимки свечей с бюджетом запросов. "
        "Ключ и права проверяются при запуске сеанса. "
        "При отсутствии доступа: «Нет доступа к потоковым котировкам/выплатам». "
        "Независимых цен платформы нет: совпадение не подтверждено, исход UNKNOWN. "
        "Просадка и walk-forward доступны в отчёте replay. Секреты не выводятся."
    )


@router.callback_query(F.data.startswith("otc:"))
async def callback(query: types.CallbackQuery):
    from bot.community import render_menu
    parts = (query.data or "").split(":")
    if len(parts) < 2:
        await query.answer("Неизвестное действие")
        return
    action = parts[1]
    chat = query.message.chat.id
    if action == "more":
        await query.answer()
        await render_menu(query.message, "⚙️ Дополнительно", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⚖️ Сравнение", callback_data="otc:earlyreport"),
             InlineKeyboardButton(text="Виртуальный баланс", callback_data="otc:wallet:show")],
            [InlineKeyboardButton(text="◀ Меню", callback_data="c:home")],
        ]))
        return
    if action in ("searchshadow", "rebound", "risklab"):
        if action == "risklab":
            from services.otc_risk_lab import report
        elif action == "rebound":
            from services.otc_rebound_report import report
        else:
            from services.otc_search_shadow import report
        await query.answer()
        text = await asyncio.to_thread(report, ROOT)
        await render_menu(query.message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Обновить", callback_data=f"otc:{action}"),
             InlineKeyboardButton(text="◀ Лаборатория", callback_data="otc:lab:S2")],
        ]))
        return
    if action == "lab":
        from services.otc_lab import MODELS, report
        model = parts[2] if len(parts) == 3 and parts[2] in MODELS else "S2"
        await query.answer()
        text = await asyncio.to_thread(report, ROOT, model)
        await render_menu(query.message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=("✓ " if name == model else "") + name,
                                  callback_data=f"otc:lab:{name}") for name in MODELS],
            [InlineKeyboardButton(text="🔄 Обновить", callback_data=f"otc:lab:{model}"),
             InlineKeyboardButton(text="◀ Меню", callback_data="c:home")],
            [InlineKeyboardButton(text="🔎 После WIN и вне пятёрки", callback_data="otc:searchshadow")],
            [InlineKeyboardButton(text="🧪 Отскок и поиск троек", callback_data="otc:rebound")],
            [InlineKeyboardButton(text="📉 Риск полного проигрыша", callback_data="otc:risklab")],
        ]))
        return
    if action in ("s2divergence", "s5divergence"):
        from services.otc_s2_divergence import (
            S2DivergenceShadow,
            S5DivergenceShadow,
            report,
        )
        await query.answer()
        text = await asyncio.to_thread(report, ROOT, observer_type=S5DivergenceShadow if action == "s5divergence" else S2DivergenceShadow)
        await render_menu(query.message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Обновить", callback_data=f"otc:{action}")],
            [InlineKeyboardButton(text="◀ Меню", callback_data="c:home")]]))
        return
    if action == "s5control":
        from services.otc_selected_portfolio import control_report
        await query.answer()
        text = "📁 Архив · сбор остановлен\n\n" + await asyncio.to_thread(control_report, ROOT)
        await render_menu(query.message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Обновить", callback_data="otc:s5control")],
            [InlineKeyboardButton(text="◀ Меню", callback_data="c:home")]]))
        return
    if action == "researcharchive":
        await query.answer()
        await render_menu(query.message, "📁 Архив тестов\nСтарые и не показавшие преимущества варианты. Данные сохранены.",
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=archive_rows()))
        return
    if action in ("quality", "dmiquality", "fivequality", "squeezequality", "consensusquality", "combinations", "entrylag", "refinement", "refinecollect", "refinevalidate", "repeatchecks", "structureexit", "pairselection", "singleentry", "selective", "falsebreak", "orderblock"):
        from services.otc_quality_shadow import STRATEGIES, report
        if action == "orderblock":
            from services.otc_order_block_shadow import report
        elif action == "falsebreak":
            from services.otc_false_break_shadow import report
        elif action == "selective":
            from services.otc_selective_shadow import report
        elif action == "pairselection":
            from services.otc_pair_selection import report
        elif action == "singleentry":
            from services.otc_consensus_research import single_entry_report as report
        elif action == "structureexit":
            from services.otc_structure_exit import report
        elif action == "repeatchecks":
            from services.otc_repeat_diagnostics import report
        elif action == "refinement":
            from services.otc_consensus_refinement import report
        elif action == "refinecollect":
            from services.otc_consensus_refinement import collection_report as report
        elif action == "refinevalidate":
            from services.otc_consensus_refinement import validation_report as report
        elif action == "dmiquality":
            from services.otc_dmi_shadow import report
        elif action == "fivequality":
            from services.otc_five_shadow import report
        elif action == "combinations":
            from services.otc_consensus_research import report
        elif action == "entrylag":
            from services.otc_consensus_research import lag_report as report
        elif action == "consensusquality":
            from services.otc_consensus_shadow import report
        elif action == "squeezequality":
            from services.otc_squeeze_shadow import STRATEGIES, report
        if len(parts) != 4 or parts[2] not in ("all",)+STRATEGIES or parts[3] not in ("all","nearhour"):
            await query.answer("Неизвестный выбор")
            return
        selected, segment = parts[2:]
        await query.answer()
        text = await asyncio.to_thread(report, ROOT, selected, segment=segment)
        await render_menu(query.message, "📁 Архив · сбор остановлен\n\n" + text,
                          reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Обновить", callback_data=query.data)],
            [InlineKeyboardButton(text="📁 Другие тесты", callback_data="otc:researcharchive"),
             InlineKeyboardButton(text="◀ Меню", callback_data="c:home")]]))
        return
    if action == "m1shadow":
        from services.otc_m1_cycles_shadow import STRATEGIES, report
        selected = parts[2] if len(parts) == 3 else "all"
        if selected not in ("all",) + STRATEGIES:
            await query.answer("Неизвестная стратегия")
            return
        await query.answer()
        text = await asyncio.to_thread(report, ROOT, selected)
        await render_menu(query.message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=code, callback_data="otc:m1shadow:"+code) for code in STRATEGIES],
            [InlineKeyboardButton(text="Все", callback_data="otc:m1shadow:all"),
             InlineKeyboardButton(text="🔄 Обновить", callback_data="otc:m1shadow:"+selected)],
            [InlineKeyboardButton(text="◀ Меню", callback_data="c:home")]]))
        return
    if action == "exhaustion":
        from services.otc_exhaustion_shadow import report
        await query.answer()
        text = await asyncio.to_thread(report, ROOT)
        await render_menu(query.message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Обновить", callback_data="otc:exhaustion"),
             InlineKeyboardButton(text="◀ Меню", callback_data="c:home")]]))
        return
    if action == "rsishadow":
        from services.otc_rsi_shadow import report
        await query.answer()
        text = await asyncio.to_thread(report, ROOT)
        await render_menu(query.message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Обновить", callback_data="otc:rsishadow"),
             InlineKeyboardButton(text="◀ Меню", callback_data="c:home")]]))
        return
    if action == "earlyreport":
        await query.answer()
        await early_report(query.message, edit=True)
        return
    if action == "earlywr" and len(parts) == 3 and parts[2] in ("7", "all"):
        await query.answer()
        await early_winrate_report(
            query.message, days=(7 if parts[2] == "7" else None), edit=True
        )
        return
    if action == "wallet" and len(parts) == 3:
        await query.answer()
        kind = parts[2]
        if kind in ("show", "cancel"):
            wallet_edits.pop(chat, None)
            await virtual_account(query.message, edit=True)
        elif kind in ("balance", "stakes", "payout"):
            wallet_edits[chat] = kind
            prompt = {
                "balance": "Введите новый текущий виртуальный баланс в рублях, например 5000. Это ручная корректировка, а не торговая прибыль.",
                "stakes": "Введите три виртуальные ставки через пробел, например 100 250 625. Уже начатые циклы сохранят прежние ставки.",
                "payout": "Введите прибыль при WIN в процентах, например 92. Уже начатые циклы сохранят прежнюю выплату.",
            }[kind]
            await render_menu(query.message,
                prompt,
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="Отмена", callback_data="otc:wallet:cancel"
                            )
                        ]
                    ]
                ),
            )
        return
    if action == "shadowcycles":
        # Older Telegram messages can still contain legacy buttons.
        await query.answer()
        from bot.community import overview_text, sources
        await render_menu(query.message,
            await asyncio.to_thread(overview_text),
            reply_markup=sources(), parse_mode=None,
        )
        return
    if action == "validation":
        await query.answer("XGBoost отключён", show_alert=True)
        return
    if action == "groqrecovery":
        await query.answer()
        recovery = getattr(service, "unknown_recovery", None)
        if recovery is None:
            await render_menu(query.message,"Groq recovery ещё не запущен.")
            return
        status = (
            recovery.groq.status()
            if recovery.groq is not None
            else "Groq recovery · API-ключ не подключён"
        )
        await render_menu(query.message,
            "🟣 UNKNOWN recovery\n"
            f"Последний проход: восстановлено {recovery.last_recovered}\n"
            f"Осталось символов с неизвестными исходами: {recovery.last_pending}\n"
            + ("⏸ Архивная проверка на паузе до завершения торгового сеанса\n"
               if getattr(recovery, "paused_for_signals", False) else "")
            + status,
            parse_mode=None,
        )
        return
    if action == "shadow":
        await query.answer()
        from bot.community import overview_text, sources
        await render_menu(query.message,
            await asyncio.to_thread(overview_text),
            reply_markup=sources(), parse_mode=None,
        )
        return
    if action == "panel" and len(parts) == 3 and parts[2] in ("show", "hide"):
        await query.answer()
        expanded = parts[2] == "show"
        text = await asyncio.to_thread(panel_text)
        if expanded and not getattr(getattr(service, "config", None), "cycles_only", False):
            text += "\n\n" + await asyncio.to_thread(strategy_status, service)
        keyboard = menu(chat, expanded)
        if query.message.text != text or query.message.reply_markup != keyboard:
            await query.message.edit_text(text, reply_markup=keyboard)
        return
    if action == "confirmations" and len(parts) == 2:
        await query.answer()
        await send_confirmations(query.message)
        return
    if action == "mlstats":
        await query.answer("XGBoost отключён", show_alert=True)
        return
    if action in ("groqstats", "primarystats", "broadstats", "cyclestats"):
        preview_name = {
            "cyclestats": "cycle_preview",
            "groqstats": "groq_preview",
            "primarystats": "main_ready",
            "broadstats": "main_broad",
        }[action]
        if (
            len(parts) not in (3, 4)
            or parts[2] not in ("all", "1", "2", "3", "5", "15")
            or (len(parts) == 4 and parts[3] not in ("today", "all"))
            or not hasattr(service, preview_name)
        ):
            await query.answer("Тест ещё не запущен")
            return
        await query.answer()
        period = parts[3] if len(parts) == 4 else "all"
        since = stats_epoch()
        if period == "today":
            midnight = datetime.now(ZoneInfo("Europe/Moscow")).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            since = max(since, midnight.timestamp())
        seconds = None if parts[2] == "all" else int(parts[2]) * 60
        text = await asyncio.to_thread(
            getattr(service, preview_name).journal.stats, seconds, since
        )
        if action == "groqstats":
            text += "\n" + await asyncio.to_thread(service.groq_preview.client.status)
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Все" if key == "all" else key + " мин",
                        callback_data="otc:" + action + ":" + key + ":" + period,
                    )
                    for key in (
                        ("all", "2", "5", "15")
                        if action == "cyclestats"
                        else ("all", "1", "2", "3", "5", "15")
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=("✅ " if period == key else "") + label,
                        callback_data=f"otc:{action}:{parts[2]}:{key}",
                    )
                    for key, label in (
                        ("today", "Сегодня МСК"),
                        ("all", "После сброса"),
                    )
                ],
            ]
        )
        if query.message.text != text:
            await render_menu(query.message,text, reply_markup=keyboard)
        return
    if action in ("stats", "cycles"):
        cycles = action == "cycles"
        if len(parts) == 2:
            await query.answer()
            await render_menu(query.message,
                "Выбери экспирацию:", reply_markup=stats_menu(cycles=cycles)
            )
        elif (
            len(parts) == 4
            and parts[2]
            in (("1", "5", "15") if cycles else ("all", "1", "2", "3", "5", "15"))
            and parts[3] in ("24h", "7d", "30d", "all")
        ):
            await query.answer()
            duration = {"24h": 86400, "7d": 604800, "30d": 2592000, "all": None}[
                parts[3]
            ]
            since = time.time() - duration if duration else 0
            if not cycles:
                since = max(since, stats_epoch())
            rows = await asyncio.to_thread(
                service.db.virtual_stats,
                since,
                None if parts[2] == "all" else int(parts[2]) * 60,
            )
            if cycles:
                cycle_stats = await asyncio.to_thread(
                    read_stats, service.db, int(parts[2]) * 60, since
                )
                text = format_cycles(cycle_stats, int(parts[2]))
                if settings.primary_mode == "ready":
                    text = "Архив условных планов\n" + text
            else:
                if getattr(
                    settings, "primary_mode", "conditional"
                ) == "ready" and hasattr(service, "main_ready"):
                    text = await asyncio.to_thread(
                        service.main_ready.journal.stats,
                        None if parts[2] == "all" else int(parts[2]) * 60,
                        since,
                    )
                else:
                    text = compact_stats(
                        rows, None if parts[2] == "all" else int(parts[2])
                    )
            if query.message.text != text:
                await query.message.edit_text(
                    text, reply_markup=stats_menu(parts[3], cycles=cycles)
                )
        else:
            await query.answer("Недопустимый выбор")
        return
    if action == "tf" and len(parts) == 3 and parts[2] in ("all", "1", "2", "5", "15"):
        if parts[2] not in ("all", "1"):
            await query.answer("Доступна только экспирация M1", show_alert=True)
            return
        choices[chat] = TIMEFRAMES
        if getattr(getattr(service, "config", None), "cycles_only", False) and hasattr(
            service, "cycle_preview"
        ):
            service.cycle_preview.allowed_timeframes = choices[chat]
        await query.answer("Экспирации выбраны")
        await query.message.edit_reply_markup(
            reply_markup=menu(chat, query.message.text != MENU_TITLE)
        )
    elif (
        action == "start"
        and len(parts) == 3
        and parts[2] in ("0", "30", "60", "120", "240", "480")
    ):
        started = await service.start(
            query.bot, chat, int(parts[2]), choices.get(chat, TIMEFRAMES)
        )
        await query.answer("Проверяю доступ" if started else "Сеанс уже запущен")
        keyboard = menu(chat, query.message.text != MENU_TITLE)
        if query.message.reply_markup != keyboard:
            await query.message.edit_reply_markup(reply_markup=keyboard)

    elif action == "observer_stop" and len(parts) == 2:
        (ROOT / "data" / "observer.stop").parent.mkdir(parents=True, exist_ok=True)
        (ROOT / "data" / "observer.stop").touch()
        await query.answer("Наблюдатель останавливается")
    elif action == "stop" and len(parts) == 2:
        (ROOT / "data" / "observer.stop").parent.mkdir(parents=True, exist_ok=True)
        (ROOT / "data" / "observer.stop").touch()
        service.user_stopped = True
        stopped = await service.stop()
        await query.answer("Остановлено" if stopped else "Уже остановлен")
        keyboard = menu(chat, query.message.text != MENU_TITLE)
        if query.message.reply_markup != keyboard:
            await query.message.edit_reply_markup(reply_markup=keyboard)
    elif action == "status" and len(parts) == 2:
        await query.answer()
        indicators = await asyncio.to_thread(strategy_status, service)
        await render_menu(query.message,
            MENU_TITLE + "\n\n" + indicators, reply_markup=menu(chat, True)
        )
    else:
        await query.answer("Недопустимый выбор")
