import asyncio
import html
import logging
import os
import shutil
import tempfile

from aiogram import Bot, F, Router
from aiogram.filters import CommandStart
from aiogram.types import (CallbackQuery, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, InputMediaPhoto, Message)

from .. import config, db, downloader as dl, sponsors, texts

log = logging.getLogger(__name__)
router = Router()
sem = asyncio.Semaphore(config.MAX_CONCURRENT)
inflight: set = set()


def _fs(path):
    return FSInputFile(path, chunk_size=1 << 20)   # 1 MB read chunks (default 64 KB is slow for big files)


def fmt_dur(s):
    if not s:
        return ""
    s = int(s)
    h, m, sec = s // 3600, s % 3600 // 60, s % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"


def card_text(info, platform):
    title = html.escape((info["title"] or "Без названия").strip().split("\n")[0][:150])
    lines = [f"🎬 <b>{title}</b>", ""]
    if info["uploader"]:
        lines.append(f"👤 Автор: {html.escape(info['uploader'][:60])}")
    if info["duration"]:
        lines.append(f"⏱ Длительность: {fmt_dur(info['duration'])}")
    lines.append(f"🌐 Платформа: {dl.LABELS[platform]}")
    lines += ["", "📥 Выбери качество для скачивания:"]
    return "\n".join(lines)


def quality_kb(token, heights, ru=False):
    q, a = ("Q", "A") if ru else ("q", "a")   # capital letters => ask for audio language next
    btns = [InlineKeyboardButton(text=f"🎬 {h}p", callback_data=f"{q}:{token}:{h}") for h in heights]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([InlineKeyboardButton(text="🎵 Аудио", callback_data=f"{a}:{token}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def lang_kb(token, h):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🇬🇧 Оригинал", callback_data=f"l:{token}:{h}:o"),
        InlineKeyboardButton(text="🇷🇺 Русский", callback_data=f"l:{token}:{h}:r")]])


@router.message(CommandStart())
async def start(m: Message):
    await db.upsert_user(m.from_user)
    await m.answer(texts.WELCOME)


@router.message(F.text & ~F.text.startswith("/"))
async def on_text(m: Message, bot: Bot):
    await db.upsert_user(m.from_user)
    url = dl.extract_url(m.text)
    if not url:
        return await m.answer(texts.ERR_LINK)
    platform = dl.detect(url)
    if not platform:
        return await m.answer(texts.ERR_UNSUPPORTED)
    if await db.is_banned(m.from_user.id):
        return await m.answer(texts.ERR_BANNED)
    token = await db.save_request(m.from_user.id, url)
    miss = await sponsors.missing(bot, m.from_user.id)
    if miss:
        return await m.answer(await db.get_setting("sponsor_text"),
                              reply_markup=sponsors.gate_kb(miss, token))
    await send_card(bot, m.chat.id, token, url, platform)


IMG_EXT = (".jpg", ".jpeg", ".png", ".webp")


async def send_photos(bot: Bot, chat_id, url, platform, status) -> bool:
    tmp = tempfile.mkdtemp(dir=_tmp())
    try:
        await status.edit_text("📥 Загружаю фото…")
        files = await asyncio.wait_for(dl.gallery(url, tmp), 200)
        imgs = [f for f in files if f.lower().endswith(IMG_EXT)]
        vids = [f for f in files if f.lower().endswith((".mp4", ".mov", ".webm"))]
        if not imgs and not vids:
            return False
        imgs = [await dl.photo_friendly(f) for f in imgs]
        vids = [await dl.ios_friendly(f) for f in vids]
        for i in range(0, len(imgs), 10):
            chunk = imgs[i:i + 10]
            try:
                if len(chunk) == 1:
                    await bot.send_photo(chat_id, _fs(chunk[0]))
                else:
                    await bot.send_media_group(
                        chat_id, [InputMediaPhoto(media=_fs(f)) for f in chunk])
            except Exception:
                log.warning("send photo failed, sending as documents", exc_info=True)
                for f in chunk:
                    await bot.send_document(chat_id, _fs(f))
        for f in vids:
            await _send(bot, chat_id, "video", _fs(f), f)
        await db.add_download(chat_id, platform, url, "photo", "ok")
        try:
            await status.delete()
        except Exception:
            pass
        return True
    except Exception:
        log.warning("photo flow failed url=%s", url)
        return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def send_card(bot: Bot, chat_id, token, url, platform):
    status = await bot.send_message(chat_id, "🔎 Получаю информацию…")
    try:
        await asyncio.wait_for(_card(bot, chat_id, token, url, platform, status), 180)
    except asyncio.TimeoutError:
        log.warning("link processing timed out: %s", url)
        try:
            await status.edit_text(texts.ERR_NOTHING)
        except Exception:
            await bot.send_message(chat_id, texts.ERR_NOTHING)


async def _card(bot: Bot, chat_id, token, url, platform, status):
    info = None
    err = None
    try:
        info = await dl.get_info(url)
    except dl.DownloadError as e:
        err = e
    if platform in ("instagram", "pinterest") and not (info and info["heights"]):
        if await send_photos(bot, chat_id, url, platform, status):
            return
    if info is None:
        await status.edit_text(texts.ERR_YT_BLOCKED if isinstance(err, dl.BlockedError)
                               else texts.ERR_FETCH)
        return
    try:
        await status.delete()
    except Exception:
        pass
    if info["heights"]:
        text, kb = card_text(info, platform), quality_kb(token, info["heights"], info.get("ru_dub"))
        if info["thumbnail"]:
            try:
                return await bot.send_photo(chat_id, info["thumbnail"], caption=text, reply_markup=kb)
            except Exception:
                pass
        return await bot.send_message(chat_id, text, reply_markup=kb)
    if info["photos"]:
        try:
            if len(info["photos"]) == 1:
                await bot.send_photo(chat_id, info["photos"][0])
            else:
                await bot.send_media_group(chat_id, [InputMediaPhoto(media=p) for p in info["photos"]])
            await db.add_download(chat_id, platform, url, "photo", "ok")
            return
        except Exception:
            log.exception("send photos failed")
    await bot.send_message(chat_id, texts.ERR_FETCH)


@router.callback_query(F.data.startswith("chk:"))
async def on_check(cb: CallbackQuery, bot: Bot):
    token = cb.data.split(":", 1)[1]
    req = await db.get_request(token, cb.from_user.id)
    if not req:
        await cb.answer(texts.ERR_EXPIRED, show_alert=True)
        return
    key = ("chk", token)
    if key in inflight:
        return await cb.answer("Проверяю…")
    inflight.add(key)
    try:
        miss = await sponsors.missing(bot, cb.from_user.id)
        if miss:
            await cb.answer("Подписка ещё не подтверждена. Подпишись и повтори проверку.",
                            show_alert=True)
            try:
                await cb.message.edit_reply_markup(reply_markup=sponsors.gate_kb(miss, token))
            except Exception:
                pass
            return
        await cb.answer("✅ Подписка подтверждена!")
        try:
            await cb.message.delete()
        except Exception:
            pass
        await send_card(bot, cb.message.chat.id, token, req["url"], dl.detect(req["url"]))
    finally:
        inflight.discard(key)


@router.callback_query(F.data.startswith(("Q:", "A:")))
async def ask_lang(cb: CallbackQuery):
    parts = cb.data.split(":")
    token = parts[1]
    h = int(parts[2]) if parts[0] == "Q" else 0
    if not await db.get_request(token, cb.from_user.id):
        return await cb.answer(texts.ERR_EXPIRED, show_alert=True)
    try:
        await cb.message.edit_reply_markup(reply_markup=lang_kb(token, h))
    except Exception:
        pass
    await cb.answer(texts.PICK_LANG)


@router.callback_query(F.data.startswith(("q:", "a:", "l:")))
async def on_pick(cb: CallbackQuery, bot: Bot):
    parts = cb.data.split(":")
    lang = "o"
    if parts[0] == "l":
        token, height, lang = parts[1], int(parts[2]), parts[3]
        kind = "audio" if height == 0 else "video"
    else:
        kind = "audio" if parts[0] == "a" else "video"
        token = parts[1]
        height = int(parts[2]) if kind == "video" else 0
    req = await db.get_request(token, cb.from_user.id)
    if not req:
        return await cb.answer(texts.ERR_EXPIRED, show_alert=True)
    if await db.is_banned(cb.from_user.id):
        return await cb.answer(texts.ERR_BANNED, show_alert=True)
    key = (token, kind, height, lang)
    if key in inflight:
        return await cb.answer("Уже загружаю…")
    inflight.add(key)
    await cb.answer()
    url, platform = req["url"], dl.detect(req["url"])
    chat_id = cb.message.chat.id
    cache_key = f"v4|{url}|{kind}|{height}|{lang}"
    status = await bot.send_message(chat_id, "⏳ Подготавливаю файл…")
    tmp = tempfile.mkdtemp(dir=_tmp())
    try:
        cached = await db.cache_get(cache_key)
        if cached:
            await _send(bot, chat_id, kind, cached["file_id"])
        else:
            async with sem:
                await status.edit_text("📥 Загружаю…" if kind == "audio" else "📥 Загружаю видео…")
                timeout = await db.get_int("download_timeout_s")
                path = await asyncio.wait_for(dl.download(url, kind, height, tmp, lang), timeout)
                if kind == "video":
                    path = await dl.ios_friendly(path)   # so "Save to gallery" works on iPhone
            size = os.path.getsize(path)
            if size > await db.get_int("max_file_mb") * 1024 * 1024:
                await status.edit_text(texts.ERR_BIG)
                await db.add_download(cb.from_user.id, platform, url, kind, "too_big")
                return
            limit = config.upload_limit_bytes()
            if size <= limit:
                msg = await _send(bot, chat_id, kind, _fs(path), path)
                fid = (msg.video or msg.audio or msg.document).file_id
                await db.cache_put(cache_key, fid, kind)
            elif kind == "video":
                await status.edit_text("✂️ Файл большой, отправляю частями…")
                parts = await dl.split(path, limit)
                for i, part in enumerate(parts, 1):
                    await _send(bot, chat_id, "video", _fs(part), part,
                                caption=f"Часть {i}/{len(parts)}")
            else:
                await status.edit_text(texts.ERR_BIG)
                return
        await db.add_download(cb.from_user.id, platform, url, kind, "ok")
        for m in (status, cb.message):
            try:
                await m.delete()
            except Exception:
                pass
    except Exception as e:
        log.exception("download failed url=%s kind=%s", url, kind)
        await db.add_download(cb.from_user.id, platform, url, kind, "error")
        try:
            msg = str(e).lower()
            if isinstance(e, dl.BlockedError):
                txt = texts.ERR_YT_BLOCKED
            elif lang == "r" and ("russian" in msg or "requested format" in msg):
                txt = texts.ERR_NO_RU
            else:
                txt = texts.ERR_DOWNLOAD
            await status.edit_text(txt)
        except Exception:
            pass
    finally:
        inflight.discard(key)
        shutil.rmtree(tmp, ignore_errors=True)


def _tmp():
    os.makedirs(config.TMP_DIR, exist_ok=True)
    return config.TMP_DIR


async def _send(bot, chat_id, kind, file, path=None, **extra):
    if kind == "audio":
        return await bot.send_audio(chat_id, file, **extra)
    kw = {}
    if path:
        pr = await asyncio.get_running_loop().run_in_executor(None, dl.probe_video, path)
        if pr:
            kw = {"width": pr[0], "height": pr[1], "duration": pr[2]}
    return await bot.send_video(chat_id, file, supports_streaming=True, **kw, **extra)
