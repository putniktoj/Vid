import logging
import time

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from . import db

log = logging.getLogger(__name__)


async def active():
    return await db.all_("SELECT * FROM sponsors WHERE active=1 AND "
                         "(ends_at IS NULL OR ends_at>?)", (int(time.time()),))


async def is_member(bot: Bot, chat_id, user_id) -> bool:
    try:
        m = await bot.get_chat_member(chat_id, user_id)
    except Exception as e:  # technical error => NOT subscribed
        log.warning("getChatMember failed chat=%s: %s", chat_id, e)
        return False
    return m.status in ("member", "administrator", "creator") or (
        m.status == "restricted" and getattr(m, "is_member", False))


async def missing(bot: Bot, user_id):
    if await db.get_setting("sponsor_gate_enabled") != "1":
        return []
    return [s for s in await active() if not await is_member(bot, s["chat_id"], user_id)]


def gate_kb(miss, token):
    btns = [InlineKeyboardButton(text="➕ Подписаться", url=s["url"]) for s in miss]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([InlineKeyboardButton(text="✅ Проверить подписку", callback_data=f"chk:{token}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
