import os
import secrets
import time

import aiosqlite

from . import config, texts

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
  joined_at INTEGER, last_seen INTEGER,
  banned INTEGER DEFAULT 0, ban_reason TEXT);
CREATE TABLE IF NOT EXISTS sponsors(
  id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, title TEXT, url TEXT,
  active INTEGER DEFAULT 1, created_at INTEGER, ends_at INTEGER);
CREATE TABLE IF NOT EXISTS downloads(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, platform TEXT,
  url TEXT, kind TEXT, status TEXT, created_at INTEGER);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS requests(
  token TEXT PRIMARY KEY, user_id INTEGER, url TEXT, created_at INTEGER);
CREATE TABLE IF NOT EXISTS file_cache(
  key TEXT PRIMARY KEY, file_id TEXT, kind TEXT, created_at INTEGER);
"""

DEFAULTS = {
    "sponsor_gate_enabled": "1",
    "sponsor_text": texts.GATE_DEFAULT,
    "max_file_mb": "4000",
    "request_ttl_min": "60",
    "download_timeout_s": "3600",
}

_db: aiosqlite.Connection | None = None


async def init():
    global _db
    d = os.path.dirname(config.DB_PATH)
    if d:
        os.makedirs(d, exist_ok=True)
    _db = await aiosqlite.connect(config.DB_PATH)
    _db.row_factory = aiosqlite.Row
    await _db.executescript(SCHEMA)
    for k, v in DEFAULTS.items():
        await _db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))
    await _db.commit()


async def execute(sql, args=()):
    cur = await _db.execute(sql, args)
    await _db.commit()
    return cur


async def one(sql, args=()):
    cur = await _db.execute(sql, args)
    return await cur.fetchone()


async def all_(sql, args=()):
    cur = await _db.execute(sql, args)
    return await cur.fetchall()


# --- settings
async def get_setting(key):
    r = await one("SELECT value FROM settings WHERE key=?", (key,))
    return r["value"] if r else DEFAULTS.get(key, "")


async def get_int(key):
    try:
        return int(await get_setting(key))
    except ValueError:
        return int(DEFAULTS[key])


async def set_setting(key, value):
    await execute("INSERT INTO settings(key,value) VALUES(?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


# --- users
async def upsert_user(u):
    now = int(time.time())
    await execute(
        "INSERT INTO users(id,username,first_name,joined_at,last_seen) VALUES(?,?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET username=excluded.username,"
        "first_name=excluded.first_name,last_seen=excluded.last_seen",
        (u.id, u.username, u.first_name, now, now))


async def is_banned(uid):
    r = await one("SELECT banned FROM users WHERE id=?", (uid,))
    return bool(r and r["banned"])


# --- requests (pending links, survive restarts, have TTL)
async def save_request(uid, url):
    token = secrets.token_urlsafe(6)
    await execute("INSERT INTO requests VALUES(?,?,?,?)", (token, uid, url, int(time.time())))
    return token


async def get_request(token, uid):
    ttl = await get_int("request_ttl_min") * 60
    await execute("DELETE FROM requests WHERE created_at<?", (int(time.time()) - ttl,))
    r = await one("SELECT * FROM requests WHERE token=? AND user_id=?", (token, uid))
    return r


# --- downloads / cache
async def add_download(uid, platform, url, kind, status):
    await execute("INSERT INTO downloads(user_id,platform,url,kind,status,created_at) "
                  "VALUES(?,?,?,?,?,?)", (uid, platform, url, kind, status, int(time.time())))


async def cache_get(key):
    return await one("SELECT file_id,kind FROM file_cache WHERE key=?", (key,))


async def cache_put(key, file_id, kind):
    await execute("INSERT OR REPLACE INTO file_cache VALUES(?,?,?,?)",
                  (key, file_id, kind, int(time.time())))
