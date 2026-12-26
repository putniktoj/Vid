import os

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ADMIN_ID = int(os.environ.get("ADMIN_TELEGRAM_ID", "0") or 0)
DB_PATH = os.environ.get("DB_PATH", "data/bot.db")
PORT = int(os.environ.get("PORT", "8080"))
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT", "3"))
TMP_DIR = os.environ.get("TMP_DIR", "/tmp/mdl")
COOKIES_FILE = os.environ.get("COOKIES_FILE", "")
PROXY_URL = os.environ.get("PROXY_URL", "")
LOCAL_API_URL = os.environ.get("LOCAL_API_URL", "")  # e.g. http://127.0.0.1:8081


def upload_limit_bytes():
    # local Bot API server: up to 2000 MB; cloud API: 50 MB
    return (1900 if LOCAL_API_URL else 48) * 1024 * 1024
