import asyncio
import base64
import logging
import os

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.types import BotCommand
from aiohttp import web

from . import config, db, logbuf, texts
from .handlers import admin, user


async def health_server():
    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(text="ok"))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", config.PORT).start()


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    h = logbuf.RingHandler()
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(h)
    if not config.BOT_TOKEN:
        raise SystemExit("BOT_TOKEN is not set")
    b64 = os.environ.get("COOKIES_B64")
    if b64:
        with open("/tmp/cookies.txt", "wb") as f:
            f.write(base64.b64decode(b64))
        config.COOKIES_FILE = "/tmp/cookies.txt"
    await db.init()
    session = None
    if config.LOCAL_API_URL:
        session = AiohttpSession(api=TelegramAPIServer.from_base(config.LOCAL_API_URL, is_local=True),
                                 timeout=7200)
    bot = Bot(config.BOT_TOKEN, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(admin.router)  # before user router: FSM states take priority
    dp.include_router(user.router)
    await bot.set_my_short_description(texts.SHORT)
    await bot.set_my_description(texts.DESCRIPTION)
    await bot.set_my_commands([BotCommand(command="start", description="Start")])
    await health_server()
    await bot.delete_webhook(drop_pending_updates=False)
    logging.info("Bot started")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
