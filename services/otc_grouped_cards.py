"""Durable per-chat cards. Strategy journals and eligibility remain independent."""

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from services.otc_public_broadcast import STRATEGY_IDS, public_text


def entry_key(row):
    return (
        row.get("raw_symbol") or row["symbol"],
        row["direction"],
        row["entry_at"],
        row["seconds"],
        row["expires_at"],
    )


def combine(rows):
    """Never select the most favourable result when sources disagree."""
    result = dict(rows[0])
    outcomes = {r["outcome"] for r in rows}
    result["outcome"] = (
        next(iter(outcomes))
        if len(outcomes) == 1
        else ("PENDING" if "PENDING" in outcomes else "UNKNOWN")
    )
    attempts = [r.get("attempts") or [] for r in rows]
    prefix = []
    for states in zip(*attempts):
        if len(set(states)) != 1:
            break
        prefix.append(states[0])
        if states[0] != "LOSS":
            break
    result["attempts"] = prefix
    return result


def unique_entries(rows):
    groups = {}
    for row in rows:
        groups.setdefault(entry_key(row), []).append(row)
    return [combine(group) for group in groups.values()]


def render(rows):
    signal = combine(rows)
    methods = sorted({STRATEGY_IDS.get(r.get("strategy"), "S?") for r in rows})
    if 'Тройное согласование' in methods:
        methods.remove('Тройное согласование')
        methods.insert(0, 'Тройное согласование S1+S2+S5')
    lines = public_text(signal).splitlines()
    lines[0] = "СИГНАЛ · " + lines[0].split(" · ", 1)[1]
    lines.insert(2, ("Модели: " if any(r.get('strategy') == 'triple_agreement' for r in rows) else "Подтвердили: ") + ", ".join(methods))
    if len({(r["outcome"], tuple(r.get("attempts") or [])) for r in rows}) > 1:
        lines.append(
            "Уточнение по методам: "
            + "; ".join(
                STRATEGY_IDS.get(r.get("strategy"), "S?") + ": " + r["outcome"]
                for r in rows
            )
        )
    lines.append("Повтор только после LOSS; после WIN, ничьей или ❔ остановиться.")
    return "\n".join(lines)


class GroupedCards:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.locks = {}
        with closing(self.db()) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS cards(chat INTEGER, key TEXT, message INTEGER, "
                "payload TEXT NOT NULL, PRIMARY KEY(chat,key))"
            )
            db.commit()

    def db(self):
        return sqlite3.connect(self.path, timeout=3)

    def read(self, chat, key=None, message=None):
        with closing(self.db()) as db:
            if key is not None:
                return db.execute(
                    "SELECT key,message,payload FROM cards WHERE chat=? AND key=?",
                    (chat, key),
                ).fetchone()
            return db.execute(
                "SELECT key,message,payload FROM cards WHERE chat=? AND message=?",
                (chat, message),
            ).fetchone()

    def save(self, chat, key, message, rows):
        # Allowlist: never persist private virtual-wallet fields.
        fields = (
            "id",
            "origin",
            "strategy",
            "symbol",
            "raw_symbol",
            "direction",
            "seconds",
            "entry_at",
            "expires_at",
            "outcome",
            "attempts",
        )
        payload = json.dumps(
            [{k: r[k] for k in fields if k in r} for r in rows], ensure_ascii=False
        )
        with closing(self.db()) as db:
            db.execute(
                "INSERT OR REPLACE INTO cards VALUES(?,?,?,?)",
                (chat, key, message, payload),
            )
            db.commit()

    async def send(self, bot, chat, row):
        key = json.dumps(entry_key(row))
        async with self.locks.setdefault(chat, asyncio.Lock()):
            existing = self.read(chat, key=key)
            if existing:
                _, message, payload = existing
                if message is None:
                    raise RuntimeError(
                        "Unconfirmed grouped delivery; automatic resend suppressed"
                    )
                rows = json.loads(payload)
                rows = [r for r in rows if r["id"] != row["id"]] + [row]
                await self.edit(bot, chat, message, rows)
            else:
                rows = [row]
                self.save(
                    chat, key, None, rows
                )  # durable intent before Telegram request
                msg = await bot.send_message(chat, render(rows), parse_mode=None)
                message = msg.message_id
            self.save(chat, key, message, rows)
            return SimpleNamespace(message_id=message)

    async def edit(self, bot, chat, message, rows):
        try:
            return await bot.edit_message_text(
                render(rows), chat_id=chat, message_id=message, parse_mode=None
            )
        except Exception as exc:
            if "message is not modified" not in str(exc).lower():
                raise

    async def update(self, bot, chat, message, row, fallback):
        async with self.locks.setdefault(chat, asyncio.Lock()):
            existing = self.read(chat, message=message)
            if not existing:
                return await bot.edit_message_text(
                    fallback, chat_id=chat, message_id=message, parse_mode=None
                )
            key, _, payload = existing
            rows = json.loads(payload)
            # Only update a member already delivered to this user.
            rows = [
                dict(r, outcome=row["outcome"], attempts=row.get("attempts", []))
                if r["id"] == row["id"]
                else r
                for r in rows
            ]
            await self.edit(bot, chat, message, rows)
            self.save(chat, key, message, rows)


async def send_card(bot, chat, row, fallback):
    hub = getattr(bot, "signal_cards", None)
    if isinstance(hub, GroupedCards):
        return await hub.send(bot, chat, row)
    return await bot.send_message(chat, fallback, parse_mode=None)


async def update_card(bot, chat, message, row, fallback):
    hub = getattr(bot, "signal_cards", None)
    if isinstance(hub, GroupedCards):
        return await hub.update(bot, chat, message, row, fallback)
    return await bot.edit_message_text(
        fallback, chat_id=chat, message_id=message, parse_mode=None
    )


async def late_card(bot, chat, message, row, fallback):
    """A late joining method must not invalidate an on-time shared signal."""
    hub = getattr(bot, "signal_cards", None)
    if isinstance(hub, GroupedCards):
        async with hub.locks.setdefault(chat, asyncio.Lock()):
            existing = hub.read(chat, message=message)
            if existing:
                key, _, payload = existing
                rows = [r for r in json.loads(payload) if r["id"] != row["id"]]
                if rows:
                    await hub.edit(bot, chat, message, rows)
                    hub.save(chat, key, message, rows)
                    return
                # Retain the delivery intent so no later method resends this slot.
                hub.save(chat, key, None, [])
    return await bot.edit_message_text(
        fallback, chat_id=chat, message_id=message, parse_mode=None
    )
