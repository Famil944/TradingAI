"""Owner-only personal announcements and configurable subscriber polls."""
import asyncio
import logging

from aiogram import F, Router, types
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from config.settings import ROOT, settings
from services.otc_announcements import AnnouncementStore
from services.otc_subscribers import Subscribers

router = Router(name="announcements")
LOG = logging.getLogger(__name__)
drafts = {}
running = {}
_store = None
_subscribers = None


def store():
    global _store
    if _store is None:
        _store = AnnouncementStore(ROOT / "data" / "announcements.db")
    return _store


def subscribers():
    global _subscribers
    if _subscribers is None:
        _subscribers = Subscribers(ROOT / "data" / "subscribers.db")
    return _subscribers


def owner(user, message):
    return bool(user and message and message.chat.type == "private"
                and user.id == settings.admin_chat_id
                and message.chat.id == settings.admin_chat_id)


def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=title, callback_data=action) for title, action in line]
        for line in rows
    ])


def menu():
    return kb([
        [("✉️ Написать всем", "a:new:notice")],
        [("📊 Создать голосование", "a:new:poll")],
        [("📋 История и результаты", "a:list")],
    ])


async def open_menu(message):
    await message.answer(
        "📢 Сообщения подписчикам\n"
        "Ты сам пишешь текст и варианты голосования. Получатели — только "
        "одобренные активные подписчики, даже если их часовой сеанс сигналов "
        "не включён. Торговые сигналы не меняются.",
        reply_markup=menu(), parse_mode=None,
    )


def vote_keyboard(aid, options, selected=None, votes=None):
    """Show a voter's own selection and aggregate percentages, never identities."""
    total = sum(votes) if votes is not None else 0
    rows = []
    for index, option in enumerate(options):
        label = (("✅ " if index == selected else "☐ ")
                 + f"{index + 1}. " + option[:43])
        if votes is not None:
            count = votes[index] if index < len(votes) else 0
            label += f" — {100 * count / total:.0f}%" if total else " — 0%"
        rows.append([(label, f"a:vote:{aid}:{index}")])
    rows.append([(
        f"🔄 Обновить результаты · голосов {total}"
        if votes is not None else "📊 Посмотреть результаты",
        f"a:refresh:{aid}",
    )])
    return kb(rows)


def display(entry):
    if entry["kind"] == "notice":
        return "📢 ОБЪЯВЛЕНИЕ TRADINGAI\n\n" + entry["body"]
    choices = "\n".join(f"{i}. {option}" for i, option in enumerate(entry["options"], 1))
    return ("📊 ОПРОС TRADINGAI\n\n" + entry["body"]
            + "\n\n" + choices
            + "\n\nВыбери один вариант ответа. Свой голос можно изменить."
            + "\nВладелец бота видит, кто как проголосовал.")


def summary_text(info):
    if not info:
        return "Не найдено."
    counts = info["delivery"]
    title = "📊 Голосование" if info["kind"] == "poll" else "✉️ Объявление"
    lines = [
        f"{title} №{info['id']}",
        info["body"],
        "",
        "Доставка: ✅{sent} · ожидание {pending} · ошибки {failed} · пропущено {skipped}".format(
            **{name: counts.get(name, 0) for name in ("sent", "pending", "failed", "skipped")}
        ),
    ]
    if info["kind"] == "poll":
        total = sum(info["votes"])
        recipients = info.get("recipient_count", sum(counts.values()))
        turnout = f" ({100 * total / recipients:.0f}% адресатов)" if recipients else ""
        lines.append(f"Проголосовали: {total} из {recipients}{turnout}")
        for option, count in zip(info["options"], info["votes"]):
            pct = 100 * count / total if total else 0
            lines.append(f"• {option}: {count} ({pct:.0f}%)")
    return "\n".join(lines)


def owner_results_keyboard(aid, kind="poll"):
    rows = []
    if kind == "poll":
        rows.extend([
            [("👥 Кто как проголосовал", f"a:people:{aid}:voted:0")],
            [("⏳ Кто ещё не ответил", f"a:people:{aid}:unvoted:0")],
            [("🔄 Обновить итоги", f"a:result:{aid}")],
        ])
    rows.extend([
        [("🔁 Повторить ошибки доставки", f"a:retry:{aid}")],
        [("◀ История", "a:list")],
    ])
    return kb(rows)


def participant_label(chat_id, profiles):
    """Only used in the owner's private message; never in poll reply markup."""
    profile = profiles.get(chat_id) or {}
    name = " ".join(
        part.strip() for part in (
            profile.get("first_name") or "", profile.get("last_name") or ""
        ) if part and part.strip()
    )[:70]
    handle = (profile.get("username") or "").strip().lstrip("@")[:32]
    details = (name or "Без имени") + (f" (@{handle})" if handle else "")
    return f"{details} · ID {chat_id}"


def participant_text(info, kind, total, rows, profiles, page):
    title = ("👥 Кто как проголосовал" if kind == "voted"
             else "⏳ Кто не ответил (только доставленные опросы)")
    lines = [f"{title} · опрос №{info['id']}", info["body"][:180],
             f"Всего: {total} · страница {page + 1}", ""]
    current = None
    for row in rows:
        if kind == "voted":
            index = row["option_index"]
            if index != current:
                current = index
                option = info["options"][index] if 0 <= index < len(info["options"]) else "?"
                lines.append(f"Вариант {index + 1}: {option[:75]}")
        lines.append("• " + participant_label(row["chat_id"], profiles))
    if not rows:
        lines.append("Здесь пока никого нет.")
    if kind == "unvoted":
        lines.append("\nЭто пользователи с отметкой об успешной отправке, "
                     "которые ещё не голосовали.")
    return "\n".join(lines)


async def active_ids():
    """Snapshot recipients once; later subscribers never inherit older messages."""
    ids, offset, now = [], 0, __import__("time").time()
    while True:
        part = await asyncio.to_thread(subscribers().active, 200, offset, now)
        if not part:
            return ids
        ids.extend(int(chat_id) for chat_id, _ in part)
        offset += len(part)


async def deliver(bot, aid):
    entry = await asyncio.to_thread(store().get, aid)
    if not entry:
        return
    try:
        while True:
            batch = await asyncio.to_thread(store().pending, aid, 100)
            if not batch:
                break
            for chat_id in batch:
                # Subscription can expire during a large broadcast.
                status = await asyncio.to_thread(subscribers().status, chat_id)
                if status["state"] != "approved":
                    await asyncio.to_thread(store().delivery_state, aid, chat_id, "skipped")
                    continue
                for attempt in range(2):
                    try:
                        if entry.get("photo_file_id"):
                            await bot.send_photo(chat_id, entry["photo_file_id"],
                                                 caption=entry["body"], parse_mode=None)
                        else:
                            await bot.send_message(
                                chat_id, display(entry),
                                reply_markup=(vote_keyboard(aid, entry["options"])
                                              if entry["kind"] == "poll" else None),
                                parse_mode=None,
                            )
                        await asyncio.to_thread(store().delivery_state, aid, chat_id, "sent")
                        break
                    except TelegramRetryAfter as exc:
                        if attempt == 0:
                            await asyncio.sleep(min(float(exc.retry_after) + 1, 30))
                            continue
                        LOG.warning("Announcement %d rate-limited", aid)
                        await asyncio.to_thread(store().delivery_state, aid, chat_id, "failed")
                    except TelegramForbiddenError:
                        await asyncio.to_thread(store().delivery_state, aid, chat_id, "skipped")
                        break
                    except (TelegramBadRequest, Exception) as exc:
                        LOG.warning("Announcement %d delivery failed: %s", aid, type(exc).__name__)
                        await asyncio.to_thread(store().delivery_state, aid, chat_id, "failed")
                        break
                # Low background send rate to avoid crowding live trading signals.
                await asyncio.sleep(0.2)
    except asyncio.CancelledError:
        raise
    except Exception:
        LOG.exception("Announcement worker crashed: %d; pending recipients preserved", aid)
    finally:
        try:
            info = await asyncio.to_thread(store().summary, aid)
            if info:
                await bot.send_message(
                    settings.admin_chat_id,
                    summary_text(info),
                    reply_markup=kb([[("📋 Итоги и участники", f"a:result:{aid}")]]),
                    parse_mode=None,
                )
        except Exception:
            LOG.exception("Cannot report announcement delivery")


def spawn(bot, aid):
    if aid in running and not running[aid].done():
        return

    async def work():
        try:
            await deliver(bot, aid)
        finally:
            running.pop(aid, None)

    running[aid] = asyncio.create_task(work())


async def resume_pending(bot):
    for aid in await asyncio.to_thread(store().pending_ids):
        spawn(bot, aid)


async def stop_workers():
    tasks = list(running.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def option_controls():
    """Buttons for the owner's step-by-step poll composer."""
    return kb([
        [("✅ Готово — посмотреть опрос", "a:done")],
        [("↩️ Удалить последний ответ", "a:undo")],
        [("✏️ Изменить вопрос", "a:question")],
        [("❌ Отмена", "a:cancel")],
    ])


def preview_controls(kind):
    rows = [[("📤 Отправить подписчикам", "a:send")],
            [("✏️ Изменить текст вопроса" if kind == "poll"
              else "✏️ Изменить сообщение", "a:question")]]
    if kind == "poll":
        rows.append([("↩️ Вернуться к вариантам", "a:back")])
    else:
        rows.append([("📷 Добавить / заменить фото", "a:photo"),
                     ("Убрать фото", "a:nophoto")])
    rows.append([("❌ Отмена", "a:cancel")])
    return kb(rows)


def options_status(draft):
    """Clear instruction with every collected answer visible."""
    options = draft.get("options", [])
    listing = "\n".join(f"{i}. {item}" for i, item in enumerate(options, 1))
    return (
        f"📊 Шаг 2 из 3. Ответов добавлено: {len(options)}/8\n\n"
        + (listing + "\n\n" if listing else "")
        + "Отправь следующий вариант отдельным сообщением.\n"
        + "Или вставь несколько вариантов, каждый с новой строки — "
        + "пустые строки не мешают.\n\n"
        + "Когда добавишь хотя бы 2 ответа, нажми «✅ Готово». "
        + "Отправка подписчикам будет только после предпросмотра."
    )


def append_options(draft, content):
    """Accept one answer, multiline paste, and blank-separated answers."""
    incoming = [line.strip() for line in content.splitlines() if line.strip()]
    if not incoming:
        raise ValueError("Напиши хотя бы один вариант ответа.")
    options = draft.setdefault("options", [])
    merged = options + incoming
    if len(merged) > 8:
        raise ValueError(
            f"Можно добавить максимум 8 ответов. Уже есть {len(options)}, "
            f"новых в сообщении — {len(incoming)}."
        )
    if any(len(item) > 75 for item in merged):
        raise ValueError("Один из ответов длиннее 75 символов. Сократи его.")
    if len({item.casefold() for item in merged}) != len(merged):
        raise ValueError("Есть одинаковые ответы. Напиши разные варианты.")
    options.extend(incoming)
    return len(options)


async def show_preview(message, draft):
    if draft.get("photo_file_id"):
        if len(draft["body"].encode("utf-16-le")) // 2 > 1024:
            draft["phase"] = "body"
            await message.answer("Подпись слишком длинная для фото. Сократи текст (эмодзи могут занимать два символа).")
            return
        draft["phase"] = "confirm"
        await message.answer_photo(draft["photo_file_id"], caption=draft["body"], parse_mode=None)
        await message.answer("👁 Предпросмотр. Отправить пост?",
                             reply_markup=preview_controls(draft["kind"]), parse_mode=None)
        return
    draft["phase"] = "confirm"
    title = (
        "👁 Шаг 3 из 3. Проверь вопрос и ответы.\n"
        if draft["kind"] == "poll" else
        "👁 Шаг 2 из 2. Проверь объявление.\n"
    )
    await message.answer(
        title + "Подписчики пока ничего не получили.\n\n" + display(draft),
        reply_markup=preview_controls(draft["kind"]),
        parse_mode=None,
    )


@router.message(Command("announce"))
async def announce_command(message: types.Message):
    if owner(message.from_user, message):
        await open_menu(message)


@router.message(Command("cancel"), lambda m: owner(m.from_user, m)
                and m.from_user.id in drafts)
async def cancel_command(message: types.Message):
    drafts.pop(message.from_user.id, None)
    await message.answer("Отменено.", reply_markup=menu(), parse_mode=None)


@router.message(F.text, lambda m: owner(m.from_user, m)
                and m.from_user.id in drafts and not m.text.startswith("/"))
async def compose(message: types.Message):
    draft = drafts[message.from_user.id]
    content = (message.text or "").strip()
    phase = draft["phase"]
    if phase == "photo":
        await message.answer("Жду одно фото. Для отмены поста: /cancel")
        return
    if phase == "body":
        if not 1 <= len(content) <= 1000:
            await message.answer("Текст должен содержать от 1 до 1000 символов.")
            return
        draft["body"] = content
        if draft["kind"] == "poll":
            draft["phase"] = "options"
            draft.setdefault("options", [])
            await message.answer(options_status(draft),
                                 reply_markup=option_controls(), parse_mode=None)
        else:
            draft["options"] = []
            await show_preview(message, draft)
        return
    if phase == "options":
        try:
            append_options(draft, content)
        except ValueError as exc:
            await message.answer("⚠️ " + str(exc) + "\n\n" + options_status(draft),
                                 reply_markup=option_controls(), parse_mode=None)
            return
        await message.answer(
            "✅ Ответ сохранён.\n\n" + options_status(draft),
            reply_markup=option_controls(), parse_mode=None,
        )
        return
    if phase == "confirm":
        await message.answer(
            "Предпросмотр уже готов. Нажми «📤 Отправить» "
            "или «✏️ Изменить», если хочешь исправить текст.",
            reply_markup=preview_controls(draft["kind"]), parse_mode=None,
        )


@router.message(F.photo, lambda m: owner(m.from_user, m) and m.from_user.id in drafts)
async def compose_photo(message: types.Message):
    draft = drafts[message.from_user.id]
    if draft["kind"] != "notice":
        await message.answer("Фото можно добавить в объявление. Продолжи создание опроса текстом.")
        return
    if message.media_group_id:
        await message.answer("Пришли одно фото отдельным сообщением, без альбома.")
        return
    content = (message.caption or draft.get("body") or "").strip()
    if content and (len(content) > 1000 or len(content.encode("utf-16-le")) // 2 > 1024):
        await message.answer("Сократи подпись: до 1000 символов, с учётом лимита Telegram для эмодзи.")
        return
    draft["photo_file_id"] = message.photo[-1].file_id
    draft["options"] = []
    if not content:
        draft["phase"] = "body"
        await message.answer("📷 Фото добавлено. Теперь отправь текст поста. Отмена: /cancel")
        return
    draft["body"] = content
    await show_preview(message, draft)


@router.callback_query(F.data.startswith("a:"))
async def callbacks(query: types.CallbackQuery):
    message = query.message
    if not message or message.chat.type != "private":
        await query.answer("Только в личном чате", show_alert=True)
        return
    fields = (query.data or "").split(":")
    action = fields[1] if len(fields) > 1 else ""
    if action in ("vote", "refresh"):
        if (len(fields) != (4 if action == "vote" else 3)
                or not fields[2].isdigit()
                or (action == "vote" and not fields[3].isdigit())
                or query.from_user.id != message.chat.id):
            await query.answer("Недоступно", show_alert=True)
            return
        aid = int(fields[2])
        status = await asyncio.to_thread(subscribers().status, query.from_user.id)
        if status["state"] != "approved":
            await query.answer("Доступ закончился", show_alert=True)
            return
        if action == "vote":
            index = int(fields[3])
            ok = await asyncio.to_thread(store().vote, aid, query.from_user.id, index)
            if not ok:
                await query.answer("Опрос недоступен", show_alert=True)
                return
        elif not await asyncio.to_thread(
            store().is_recipient, aid, query.from_user.id
        ):
            await query.answer("Опрос недоступен", show_alert=True)
            return
        info = await asyncio.to_thread(store().summary, aid)
        if not info or info["kind"] != "poll":
            await query.answer("Опрос недоступен", show_alert=True)
            return
        selected = await asyncio.to_thread(store().selected, aid, query.from_user.id)
        await query.answer(
            "✅ Голос сохранён. Владелец бота видит ваш выбор."
            if action == "vote" else "📊 Результаты обновлены."
        )
        try:
            await message.edit_reply_markup(
                reply_markup=vote_keyboard(
                    aid, info["options"], selected=selected, votes=info["votes"]
                )
            )
        except TelegramBadRequest:
            pass  # Nothing to edit when percentages have not changed.
        except Exception as exc:
            LOG.warning("Poll percentage refresh failed: %s", type(exc).__name__)
        return

    if not owner(query.from_user, message):
        await query.answer("Только для владельца", show_alert=True)
        return
    user_id = query.from_user.id
    if action == "menu":
        await query.answer()
        await open_menu(message)
    elif action == "new" and len(fields) == 3 and fields[2] in ("notice", "poll"):
        drafts[user_id] = {"kind": fields[2], "phase": "body"}
        await query.answer()
        await message.answer(
            ("📊 Шаг 1 из 3. Напиши вопрос для голосования одним сообщением.\n"
             "Например: «Стоит ли продолжать развивать TradingAI?»"
             if fields[2] == "poll" else
             "✉️ Напиши текст поста или пришли одно фото с подписью. Фото можно добавить и после текста.")
            + "\n\nОтмена: /cancel",
            reply_markup=kb([[("❌ Отмена", "a:cancel")]]), parse_mode=None,
        )
    elif action == "done":
        draft = drafts.get(user_id)
        if not draft or draft.get("kind") != "poll" or draft.get("phase") != "options":
            await query.answer("Сначала создай голосование", show_alert=True)
            return
        if len(draft.get("options", [])) < 2:
            await query.answer("Добавь ещё ответы: нужно минимум 2", show_alert=True)
            return
        await query.answer()
        await show_preview(message, draft)
    elif action == "undo":
        draft = drafts.get(user_id)
        if not draft or draft.get("kind") != "poll" or draft.get("phase") != "options":
            await query.answer("Сейчас нечего удалять", show_alert=True)
            return
        if not draft.get("options"):
            await query.answer("Ответов пока нет", show_alert=True)
            return
        removed = draft["options"].pop()
        await query.answer("Последний ответ удалён")
        await message.answer(
            "↩️ Удалено: " + removed + "\n\n" + options_status(draft),
            reply_markup=option_controls(), parse_mode=None,
        )
    elif action == "back":
        draft = drafts.get(user_id)
        if not draft or draft.get("kind") != "poll" or draft.get("phase") != "confirm":
            await query.answer("Черновик не найден", show_alert=True)
            return
        draft["phase"] = "options"
        await query.answer()
        await message.answer(options_status(draft),
                             reply_markup=option_controls(), parse_mode=None)
    elif action in ("photo", "nophoto"):
        draft = drafts.get(user_id)
        if not draft or draft["kind"] != "notice":
            await query.answer("Черновик объявления не найден", show_alert=True)
            return
        await query.answer()
        if action == "nophoto":
            draft.pop("photo_file_id", None)
            await show_preview(message, draft)
        else:
            draft["phase"] = "photo"
            await message.answer("Пришли одно фото. Текст поста сохранится; подпись к новому фото заменит его. Отмена: /cancel")
    elif action == "question":
        draft = drafts.get(user_id)
        if not draft:
            await query.answer("Черновик не найден", show_alert=True)
            return
        draft["phase"] = "body"
        await query.answer()
        await message.answer(
            "✏️ Отправь новый текст вопроса или объявления одним сообщением. "
            "Уже добавленные варианты ответа сохранятся.\nОтмена: /cancel",
            reply_markup=kb([[("❌ Отмена", "a:cancel")]]), parse_mode=None,
        )
    elif action == "cancel":
        drafts.pop(user_id, None)
        await query.answer("Отменено")
        await message.answer("Создание отменено.", reply_markup=menu(), parse_mode=None)
    elif action == "send":
        draft = drafts.get(user_id)
        if not draft or draft.get("phase") != "confirm":
            await query.answer("Предпросмотр устарел", show_alert=True)
            return
        # Remove before any await: duplicate taps must never send two copies.
        drafts.pop(user_id, None)
        targets = await active_ids()
        if not targets:
            drafts[user_id] = draft
            await query.answer("Нет активных подписчиков", show_alert=True)
            return
        try:
            aid = await asyncio.to_thread(
                store().create, draft["kind"], draft["body"], draft["options"], targets,
                photo_file_id=draft.get("photo_file_id"),
            )
        except ValueError as exc:
            drafts[user_id] = draft
            await query.answer(str(exc), show_alert=True)
            return
        await query.answer("Отправка началась")
        await message.answer(
            f"✅ Рассылка №{aid} запущена для {len(targets)} подписчиков. "
            "Итоги доставки придут сюда.",
            parse_mode=None,
        )
        spawn(query.bot, aid)
    elif action == "list":
        entries = await asyncio.to_thread(store().recent, 10)
        await query.answer()
        if not entries:
            await message.answer("Рассылок пока нет.", reply_markup=menu())
            return
        await message.answer(
            "📋 Последние объявления и опросы:",
            reply_markup=kb(
                [[(f"№{e['id']} · " + ("📊 " if e["kind"] == "poll" else "✉️ ")
                    + e["body"][:28], f"a:result:{e['id']}")] for e in entries]
                + [[("◀ Назад", "a:menu")]]
            ),
        )
    elif action == "result" and len(fields) == 3 and fields[2].isdigit():
        aid = int(fields[2])
        info = await asyncio.to_thread(store().summary, aid)
        await query.answer()
        if not info:
            await message.answer("Не найдено.")
            return
        await message.answer(
            summary_text(info),
            reply_markup=owner_results_keyboard(aid, info["kind"]), parse_mode=None,
        )
    elif action == "people" and len(fields) == 5 and fields[2].isdigit() and fields[4].isdigit():
        aid, kind, page = int(fields[2]), fields[3], int(fields[4])
        if kind not in ("voted", "unvoted"):
            await query.answer("Неизвестный раздел", show_alert=True)
            return
        info = await asyncio.to_thread(store().get, aid)
        if not info or info["kind"] != "poll":
            await query.answer("Опрос не найден", show_alert=True)
            return
        page = min(page, 100000)
        total, rows = await asyncio.to_thread(
            store().participants, aid, kind, 15, page * 15
        )
        if page > 0 and page * 15 >= total:
            page = max(0, (total - 1) // 15)
            total, rows = await asyncio.to_thread(
                store().participants, aid, kind, 15, page * 15
            )
        profiles = await asyncio.to_thread(
            subscribers().profiles, [row["chat_id"] for row in rows]
        )
        controls = []
        buttons = []
        if page > 0:
            buttons.append(("◀ Назад", f"a:people:{aid}:{kind}:{page - 1}"))
        if (page + 1) * 15 < total:
            buttons.append(("Дальше ▶", f"a:people:{aid}:{kind}:{page + 1}"))
        if buttons:
            controls.append(buttons)
        controls.append([("🔄 Обновить список", f"a:people:{aid}:{kind}:{page}")])
        controls.append([("📊 К итогам", f"a:result:{aid}")])
        await query.answer()
        await message.answer(
            participant_text(info, kind, total, rows, profiles, page),
            reply_markup=kb(controls), parse_mode=None,
        )
    elif action == "retry" and len(fields) == 3 and fields[2].isdigit():
        aid = int(fields[2])
        if await asyncio.to_thread(store().get, aid) is None:
            await query.answer("Не найдено", show_alert=True)
            return
        count = await asyncio.to_thread(store().retry_failed, aid)
        spawn(query.bot, aid)
        await query.answer(f"Повторных получателей: {count}")
    else:
        await query.answer("Неизвестное действие")
