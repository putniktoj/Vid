import asyncio
import html
import logging
import shutil
import time

import yt_dlp
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton as B, InlineKeyboardMarkup as KB, Message

from .. import config, db, downloader as dl, logbuf, sponsors

log = logging.getLogger(__name__)
router = Router()
# server-side admin check on every message and callback
router.message.filter(F.from_user.id == config.ADMIN_ID)
router.callback_query.filter(F.from_user.id == config.ADMIN_ID)


class S(StatesGroup):
    user = State()
    sponsor = State()
    broadcast = State()
    ban = State()
    setval = State()
    test = State()


def kb(rows):
    return KB(inline_keyboard=rows)


HOME = [B(text="🏠 Админ-панель", callback_data="adm:home")]


def nav(back="adm:home"):
    return [[B(text="⬅️ Назад", callback_data=back), *HOME]]


def menu_kb():
    return kb([
        [B(text="📊 Статистика", callback_data="adm:stats"), B(text="👥 Пользователи", callback_data="adm:users")],
        [B(text="📢 Спонсоры", callback_data="adm:sponsors"), B(text="📨 Рассылки", callback_data="adm:bc")],
        [B(text="🚫 Блокировки", callback_data="adm:bans"), B(text="⚙️ Настройки", callback_data="adm:settings")],
        [B(text="🛠 Система", callback_data="adm:system"), B(text="📋 Логи", callback_data="adm:logs:ALL")],
        [B(text="🧪 Тестирование", callback_data="adm:test")],
    ])


async def show(cb: CallbackQuery, text, markup):
    try:
        await cb.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest:
        pass


@router.message(Command("admin"))
async def admin(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("🛠 <b>Админ-панель</b>", reply_markup=menu_kb())


@router.callback_query(F.data == "adm:home")
async def home(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(cb, "🛠 <b>Админ-панель</b>", menu_kb())
    await cb.answer()


# ---------- stats
async def _n(sql, a=()):
    return (await db.one(sql, a))[0]


@router.callback_query(F.data == "adm:stats")
async def stats(cb: CallbackQuery):
    now = int(time.time())
    d = 86400
    txt = (
        "📊 <b>Статистика</b>\n\n"
        f"👥 Всего пользователей: {await _n('SELECT COUNT(*) FROM users')}\n"
        f"🆕 Сегодня: {await _n('SELECT COUNT(*) FROM users WHERE joined_at>?', (now - d,))}\n"
        f"🆕 За 7 дней: {await _n('SELECT COUNT(*) FROM users WHERE joined_at>?', (now - 7 * d,))}\n"
        f"🆕 За 30 дней: {await _n('SELECT COUNT(*) FROM users WHERE joined_at>?', (now - 30 * d,))}\n"
        f"🔥 Активные (7 дней): {await _n('SELECT COUNT(*) FROM users WHERE last_seen>?', (now - 7 * d,))}\n\n"
        f"📥 Загрузок: {await _n('SELECT COUNT(*) FROM downloads')}\n"
        f"✅ Успешных: {await _n('SELECT COUNT(*) FROM downloads WHERE status=?', ('ok',))}\n"
        f"❌ Неудачных: {await _n('SELECT COUNT(*) FROM downloads WHERE status!=?', ('ok',))}\n\n"
        "<b>По платформам:</b>\n")
    for r in await db.all_("SELECT platform, COUNT(*) c FROM downloads GROUP BY platform ORDER BY c DESC"):
        txt += f"• {r['platform']}: {r['c']}\n"
    await show(cb, txt, kb(nav()))
    await cb.answer()


# ---------- users
@router.callback_query(F.data == "adm:users")
async def users(cb: CallbackQuery):
    rows = await db.all_("SELECT * FROM users ORDER BY joined_at DESC LIMIT 15")
    txt = "👥 <b>Последние пользователи</b>\n\n" + "\n".join(
        f"• <code>{r['id']}</code> @{r['username'] or '—'} {'🚫' if r['banned'] else ''}" for r in rows)
    await show(cb, txt, kb([[B(text="🔎 Поиск по ID", callback_data="adm:usearch")], *nav()]))
    await cb.answer()


@router.callback_query(F.data == "adm:usearch")
async def usearch(cb: CallbackQuery, state: FSMContext):
    await state.set_state(S.user)
    await cb.message.answer("Отправь Telegram ID пользователя:")
    await cb.answer()


async def user_card(uid):
    r = await db.one("SELECT * FROM users WHERE id=?", (uid,))
    if not r:
        return "Пользователь не найден.", kb(nav("adm:users"))
    cnt = await _n("SELECT COUNT(*) FROM downloads WHERE user_id=?", (uid,))
    last = await db.all_("SELECT platform,kind,status,created_at FROM downloads "
                         "WHERE user_id=? ORDER BY id DESC LIMIT 5", (uid,))
    txt = (f"👤 <b>{html.escape(r['first_name'] or '')}</b> @{r['username'] or '—'}\n"
           f"ID: <code>{uid}</code>\nЗагрузок: {cnt}\n"
           f"Статус: {'🚫 заблокирован — ' + html.escape(r['ban_reason'] or '') if r['banned'] else '✅ активен'}\n\n"
           "<b>История:</b>\n" + "\n".join(
               f"• {x['platform']} {x['kind']} {x['status']}" for x in last))
    btn = (B(text="✅ Разблокировать", callback_data=f"adm:unban:{uid}") if r["banned"]
           else B(text="🚫 Заблокировать", callback_data=f"adm:ban:{uid}"))
    return txt, kb([[btn], *nav("adm:users")])


@router.message(StateFilter(S.user))
async def user_find(m: Message, state: FSMContext):
    await state.clear()
    if not (m.text or "").strip().isdigit():
        return await m.answer("Нужен числовой ID.", reply_markup=kb(nav("adm:users")))
    t, k = await user_card(int(m.text.strip()))
    await m.answer(t, reply_markup=k)


@router.callback_query(F.data.startswith("adm:ban:"))
async def ban(cb: CallbackQuery, state: FSMContext):
    uid = int(cb.data.split(":")[2])
    await state.set_state(S.ban)
    await state.update_data(uid=uid)
    await cb.message.answer(f"Причина блокировки <code>{uid}</code> (или «-»):")
    await cb.answer()


@router.message(StateFilter(S.ban))
async def ban_reason(m: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    if "uid" not in d:  # "ban by id" flow: "<id> <reason>"
        parts = (m.text or "").split(maxsplit=1)
        if not parts or not parts[0].isdigit():
            return await m.answer("Формат: <code>ID причина</code>")
        d["uid"], reason = int(parts[0]), (parts[1] if len(parts) > 1 else "")
    else:
        reason = "" if m.text.strip() == "-" else m.text.strip()
    await db.execute("INSERT OR IGNORE INTO users(id,joined_at,last_seen) VALUES(?,?,?)",
                     (d["uid"], int(time.time()), int(time.time())))
    await db.execute("UPDATE users SET banned=1, ban_reason=? WHERE id=?", (reason, d["uid"]))
    t, k = await user_card(d["uid"])
    await m.answer(t, reply_markup=k)


@router.callback_query(F.data.startswith("adm:unban:"))
async def unban(cb: CallbackQuery):
    uid = int(cb.data.split(":")[2])
    await db.execute("UPDATE users SET banned=0, ban_reason=NULL WHERE id=?", (uid,))
    t, k = await user_card(uid)
    await show(cb, t, k)
    await cb.answer("Разблокирован")


@router.callback_query(F.data == "adm:bans")
async def bans(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    rows = await db.all_("SELECT * FROM users WHERE banned=1 LIMIT 30")
    txt = "🚫 <b>Заблокированные</b>\n\n" + ("\n".join(
        f"• <code>{r['id']}</code> {html.escape(r['ban_reason'] or '')}" for r in rows) or "Список пуст.")
    btns = [[B(text=f"✅ {r['id']}", callback_data=f"adm:unban:{r['id']}")] for r in rows[:10]]
    await show(cb, txt, kb([[B(text="➕ Заблокировать по ID", callback_data="adm:banid")], *btns, *nav()]))
    await cb.answer()


@router.callback_query(F.data == "adm:banid")
async def banid(cb: CallbackQuery, state: FSMContext):
    await state.set_state(S.ban)
    await cb.message.answer("Отправь: <code>ID причина</code>")
    await cb.answer()


# ---------- sponsors
@router.callback_query(F.data == "adm:sponsors")
async def sponsors_menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    rows = await db.all_("SELECT * FROM sponsors ORDER BY id DESC LIMIT 20")
    now = time.time()
    txt = "📢 <b>Спонсоры</b>\n\n"
    btns = []
    for r in rows:
        ended = r["ends_at"] and r["ends_at"] < now
        st = "⏹ завершён" if ended else ("🟢 активен" if r["active"] else "⏸ пауза")
        end = time.strftime(" до %d.%m.%Y", time.gmtime(r["ends_at"])) if r["ends_at"] else ""
        txt += f"#{r['id']} {html.escape(r['title'])} — {st}{end}\n"
        btns.append([B(text=f"{'⏸' if r['active'] else '▶️'} #{r['id']}", callback_data=f"adm:sptoggle:{r['id']}"),
                     B(text=f"🗑 #{r['id']}", callback_data=f"adm:spdel:{r['id']}")])
    await show(cb, txt, kb([[B(text="➕ Добавить канал", callback_data="adm:spadd")], *btns, *nav()]))
    await cb.answer()


@router.callback_query(F.data == "adm:spadd")
async def spadd(cb: CallbackQuery, state: FSMContext):
    await state.set_state(S.sponsor)
    await cb.message.answer("Отправь <code>@канал</code> или ID и (необязательно) срок в днях, например:\n"
                            "<code>@mychannel 30</code>\n\nБот должен быть админом канала.")
    await cb.answer()


@router.message(StateFilter(S.sponsor))
async def spadd_do(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    parts = (m.text or "").split()
    if not parts:
        return await m.answer("Пусто.")
    ref = parts[0] if parts[0].startswith("@") else int(parts[0]) if parts[0].lstrip("-").isdigit() else "@" + parts[0]
    days = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
    try:
        chat = await bot.get_chat(ref)
        me = await bot.get_chat_member(chat.id, bot.id)
        if me.status not in ("administrator", "creator"):
            return await m.answer("❌ Сделай бота администратором канала и повтори.")
        url = f"https://t.me/{chat.username}" if chat.username else (
            await bot.create_chat_invite_link(chat.id)).invite_link
    except Exception as e:
        log.warning("add sponsor failed: %s", e)
        return await m.answer("❌ Не удалось проверить канал. Проверь имя и права бота.")
    ends = int(time.time()) + days * 86400 if days else None
    await db.execute("INSERT INTO sponsors(chat_id,title,url,active,created_at,ends_at) VALUES(?,?,?,?,?,?)",
                     (chat.id, chat.title, url, 1, int(time.time()), ends))
    await m.answer(f"✅ Добавлен: {html.escape(chat.title)}", reply_markup=kb(nav("adm:sponsors")))


@router.callback_query(F.data.startswith("adm:sptoggle:"))
async def sptoggle(cb: CallbackQuery, state: FSMContext):
    await db.execute("UPDATE sponsors SET active=1-active WHERE id=?", (int(cb.data.split(":")[2]),))
    await sponsors_menu(cb, state)


@router.callback_query(F.data.startswith("adm:spdel:"))
async def spdel(cb: CallbackQuery, state: FSMContext):
    await db.execute("DELETE FROM sponsors WHERE id=?", (int(cb.data.split(":")[2]),))
    await sponsors_menu(cb, state)


# ---------- broadcast (any message type is copied: text/photo/video + buttons)
@router.callback_query(F.data == "adm:bc")
async def bc(cb: CallbackQuery, state: FSMContext):
    await state.set_state(S.broadcast)
    await show(cb, "📨 <b>Рассылка</b>\n\nОтправь сообщение для рассылки (текст, фото или видео).",
               kb(nav()))
    await cb.answer()


@router.message(StateFilter(S.broadcast))
async def bc_preview(m: Message, state: FSMContext, bot: Bot):
    await state.update_data(chat=m.chat.id, mid=m.message_id)
    await m.answer("👀 Предпросмотр ниже. Отправить всем?")
    await bot.copy_message(m.chat.id, m.chat.id, m.message_id)
    await m.answer("Подтвердить отправку?", reply_markup=kb([
        [B(text="✅ Отправить", callback_data="adm:bcgo"), B(text="❌ Отмена", callback_data="adm:home")]]))


@router.callback_query(F.data == "adm:bcgo")
async def bc_go(cb: CallbackQuery, state: FSMContext, bot: Bot):
    d = await state.get_data()
    await state.clear()
    if "mid" not in d:
        return await cb.answer("Нет сообщения", show_alert=True)
    await cb.answer("Отправляю…")
    ids = [r["id"] for r in await db.all_("SELECT id FROM users WHERE banned=0")]
    ok = fail = 0
    for uid in ids:
        try:
            await bot.copy_message(uid, d["chat"], d["mid"])
            ok += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.05)  # ~20 msg/s
    await cb.message.answer(f"📨 Готово.\n✅ Доставлено: {ok}\n❌ Ошибок: {fail}",
                            reply_markup=kb(nav()))


# ---------- settings
SETTINGS = {
    "sponsor_text": "Текст sponsor gate",
    "max_file_mb": "Макс. размер скачиваемого файла (МБ)",
    "request_ttl_min": "TTL запросов (мин)",
    "download_timeout_s": "Таймаут загрузки (сек)",
}


@router.callback_query(F.data == "adm:settings")
async def settings(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    gate = await db.get_setting("sponsor_gate_enabled") == "1"
    txt = f"⚙️ <b>Настройки</b>\n\nSponsor gate: {'🟢 вкл' if gate else '🔴 выкл'}\n"
    for k, label in SETTINGS.items():
        if k != "sponsor_text":
            txt += f"{label}: <b>{await db.get_setting(k)}</b>\n"
    txt += f"Одновременных загрузок: <b>{config.MAX_CONCURRENT}</b> (env MAX_CONCURRENT)"
    rows = [[B(text="🔁 Sponsor gate вкл/выкл", callback_data="adm:gate")]]
    rows += [[B(text=f"✏️ {label}", callback_data=f"adm:set:{k}")] for k, label in SETTINGS.items()]
    await show(cb, txt, kb([*rows, *nav()]))
    await cb.answer()


@router.callback_query(F.data == "adm:gate")
async def gate(cb: CallbackQuery, state: FSMContext):
    cur = await db.get_setting("sponsor_gate_enabled")
    await db.set_setting("sponsor_gate_enabled", "0" if cur == "1" else "1")
    await settings(cb, state)


@router.callback_query(F.data.startswith("adm:set:"))
async def setval(cb: CallbackQuery, state: FSMContext):
    key = cb.data.split(":")[2]
    await state.set_state(S.setval)
    await state.update_data(key=key)
    await cb.message.answer(f"Новое значение для «{SETTINGS[key]}»:")
    await cb.answer()


@router.message(StateFilter(S.setval))
async def setval_do(m: Message, state: FSMContext):
    key = (await state.get_data())["key"]
    await state.clear()
    v = (m.text or "").strip()
    if key != "sponsor_text" and not v.isdigit():
        return await m.answer("Нужно число.")
    await db.set_setting(key, v)
    await m.answer("✅ Сохранено.", reply_markup=kb(nav("adm:settings")))


# ---------- system
@router.callback_query(F.data == "adm:system")
async def system(cb: CallbackQuery, bot: Bot):
    try:
        me = await bot.get_me()
        api = f"✅ @{me.username}"
    except Exception:
        api = "❌"
    try:
        await db.one("SELECT 1")
        dbs = "✅"
    except Exception:
        dbs = "❌"
    txt = ("🛠 <b>Система</b>\n\n"
           f"Telegram API: {api}\nБаза данных: {dbs}\n"
           f"FFmpeg: {'✅' if shutil.which('ffmpeg') else '❌'}\n"
           f"ffprobe: {'✅' if shutil.which('ffprobe') else '❌'}\n"
           f"yt-dlp: ✅ {yt_dlp.version.__version__}\n"
           f"Cookies: {'✅' if config.COOKIES_FILE else '—'}\n"
           f"Прокси: {'✅' if config.PROXY_URL else '—'}\n"
           f"Активных загрузок: {len(__import__('bot.handlers.user', fromlist=['x']).inflight)}")
    await show(cb, txt, kb(nav()))
    await cb.answer()


# ---------- logs
@router.callback_query(F.data.startswith("adm:logs:"))
async def logs(cb: CallbackQuery):
    lvl = cb.data.split(":")[2]
    items = [m for l, m in logbuf.BUF if lvl == "ALL" or l == lvl][-15:]
    body = html.escape("\n".join(x[:200] for x in items))[-3500:] or "Пусто."
    await show(cb, f"📋 <b>Логи ({lvl})</b>\n\n<pre>{body}</pre>", kb([
        [B(text="Все", callback_data="adm:logs:ALL"), B(text="Ошибки", callback_data="adm:logs:ERROR"),
         B(text="Warn", callback_data="adm:logs:WARNING")], *nav()]))
    await cb.answer()


# ---------- link testing
@router.callback_query(F.data == "adm:test")
async def test(cb: CallbackQuery, state: FSMContext):
    await state.set_state(S.test)
    await cb.message.answer("🧪 Отправь ссылку для проверки:")
    await cb.answer()


@router.message(StateFilter(S.test))
async def test_do(m: Message, state: FSMContext):
    await state.clear()
    url = dl.extract_url(m.text or "")
    if not url:
        return await m.answer("Ссылка не распознана.")
    p = dl.detect(url)
    lines = [f"Платформа: {p or '❌ не поддерживается'}",
             f"FFmpeg: {'✅' if shutil.which('ffmpeg') else '❌'}"]
    if p == "youtube":
        await m.answer("🧪 Диагностика YouTube, подожди до минуты…")
        diag = await asyncio.get_running_loop().run_in_executor(None, dl.diagnose_youtube, url)
        try:
            pd = await dl.piped_streams(dl.video_id(url))
            diag.append(f"Piped (запасной путь): ✅ {pd['_base']}")
            tr = sorted({"/".join(str(a.get(k)) for k in ("audioTrackType", "audioTrackLocale", "audioTrackName"))
                         for a in pd.get("audioStreams", [])})
            diag.append("Дорожки Piped (тип/язык/имя): " + ("; ".join(tr[:8]) or "нет данных"))
        except Exception as e:
            diag.append(f"Piped (запасной путь): ❌ {str(e)[:100]}")
        return await m.answer("🧪 <b>YouTube</b>\n\n" + html.escape("\n".join(lines + diag)),
                              reply_markup=kb(nav()))
    if p:
        try:
            info = await dl.get_info(url)
            lines += ["Extractor/метаданные: ✅", f"Название: {html.escape(info['title'][:80])}",
                      f"Форматы: {info['heights'] or '—'}", f"Аудио: {'✅' if info.get('has_audio') else '—'}",
                      f"Фото: {len(info['photos'])}"]
        except Exception as e:
            lines.append(f"Extractor: ❌ {html.escape(str(e)[:100])}")
    await m.answer("🧪 <b>Результат</b>\n\n" + "\n".join(lines), reply_markup=kb(nav()))
