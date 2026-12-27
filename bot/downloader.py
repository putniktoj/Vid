import asyncio
import glob
import logging
import os
import re
import shutil
import subprocess
import time
from urllib.parse import urlparse

import yt_dlp

from . import config

log = logging.getLogger(__name__)

PLATFORMS = {
    "youtube": ("youtube.com", "youtu.be"),
    "instagram": ("instagram.com",),
    "tiktok": ("tiktok.com",),
    "pinterest": ("pinterest.com", "pin.it"),
}
LABELS = {"youtube": "YouTube", "instagram": "Instagram", "tiktok": "TikTok", "pinterest": "Pinterest"}
URL_RE = re.compile(r"https?://[^\s]+")
IMG_EXT = (".jpg", ".jpeg", ".png", ".webp")
ANSI = re.compile(r"\x1b\[[0-9;]*m")


class DownloadError(Exception):
    pass


class BlockedError(DownloadError):
    """YouTube bot challenge / HTTP 403."""


def _blocked(msg: str) -> bool:
    m = msg.lower()
    return "confirm you" in m and "bot" in m or "http error 403" in m or "sign in to" in m


_yt_blocked_until = 0.0


def _mark_blocked():
    global _yt_blocked_until
    _yt_blocked_until = time.time() + 600


def _yt_known_blocked():
    return time.time() < _yt_blocked_until


# at most 2 parallel YouTube jobs + short pause, to avoid hammering YouTube
_yt_sem = asyncio.Semaphore(2)


def extract_url(text: str):
    m = URL_RE.search(text or "")
    return m.group(0).rstrip(".,)") if m else None


def detect(url: str):
    host = (urlparse(url).hostname or "").lower()
    for name, domains in PLATFORMS.items():
        if any(host == d or host.endswith("." + d) for d in domains):
            return name
    return None


def _opts(url=None):
    o = {"quiet": True, "no_warnings": True, "noplaylist": False,
         "socket_timeout": 15, "retries": 2, "extractor_retries": 1}
    if config.COOKIES_FILE and os.path.exists(config.COOKIES_FILE):
        o["cookiefile"] = config.COOKIES_FILE
    if config.PROXY_URL and (url is None or detect(url) in ("youtube", "instagram")):
        o["proxy"] = config.PROXY_URL
    return o


def _is_video(f):
    return f.get("vcodec") not in (None, "none") and f.get("height")


def _photo(e):
    u = e.get("url") or ""
    if u.lower().split("?")[0].endswith(IMG_EXT):
        return u
    return e.get("thumbnail")


YT_ALT_CLIENTS = ["android_vr", "tv_embedded", "web_embedded", "mweb"]


def _attempts(url):
    return [None, YT_ALT_CLIENTS] if detect(url) == "youtube" else [None]


def _extract(url):
    last = None
    for clients in _attempts(url):
        o = _opts(url)
        if detect(url) == "youtube":
            o["noplaylist"] = True
        if clients:
            o["extractor_args"] = {"youtube": {"player_client": clients}}
        try:
            with yt_dlp.YoutubeDL(o) as y:
                return y.extract_info(url, download=False)
        except Exception as e:
            last = e
    raise last


async def get_info(url):
    yt = detect(url) == "youtube"
    tried_piped = False
    if yt and _yt_known_blocked():   # yt-dlp was blocked a moment ago: go straight to the fallback
        tried_piped = True
        try:
            return await piped_info(url)
        except Exception as pe:
            log.warning("piped fallback (info) failed: %s", str(pe)[:200])
    try:
        if yt:
            async with _yt_sem:
                await asyncio.sleep(0.4)
                raw = await asyncio.get_running_loop().run_in_executor(None, _extract, url)
        else:
            raw = await asyncio.get_running_loop().run_in_executor(None, _extract, url)
    except Exception as e:
        msg = ANSI.sub("", str(e))[:300]
        log.warning("extract failed %s: %s", url, msg)
        if yt and _blocked(msg):
            _mark_blocked()
        if yt and not tried_piped:
            try:
                return await piped_info(url)
            except Exception as pe:
                log.warning("piped fallback (info) failed: %s", str(pe)[:200])
        raise (BlockedError if _blocked(msg) else DownloadError)(msg) from e
    return summarize(raw)


def _has_ru_dub(fmts):
    """True only if a *dubbed* Russian audio track exists (not when the video is natively Russian)."""
    for f in fmts:
        if f.get("acodec") in (None, "none"):
            continue
        lang = str(f.get("language") or "").lower()
        note = str(f.get("format_note") or "").lower()
        if lang.startswith("ru") and "dub" in note:
            return True
    return False


def summarize(info):
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        vids = [e for e in entries if any(_is_video(f) for f in e.get("formats") or [])]
        if not vids:
            photos = [p for p in (_photo(e) for e in entries) if p]
            return {"title": info.get("title") or "", "uploader": info.get("uploader") or "",
                    "duration": None, "thumbnail": None, "heights": [], "photos": photos[:10],
                    "ru_dub": False}
        info = {**vids[0], "uploader": vids[0].get("uploader") or info.get("uploader")}
    fmts = info.get("formats") or []
    all_h = {f["height"] for f in fmts if _is_video(f) and f["height"] >= 144}
    avc_h = {f["height"] for f in fmts if _is_video(f) and f["height"] >= 144
             and str(f.get("vcodec") or "").lower().startswith(("avc1", "h264"))}
    heights = sorted(avc_h or all_h)   # only heights we can deliver as iPhone-saveable H.264
    photos = []
    if not heights:
        p = _photo(info)
        photos = [p] if p else []
    return {"title": info.get("title") or info.get("description") or "",
            "uploader": info.get("uploader") or info.get("channel") or "",
            "duration": info.get("duration"), "thumbnail": info.get("thumbnail"),
            "heights": heights, "photos": photos,
            "has_audio": any(f.get("acodec") not in (None, "none") for f in fmts),
            "ru_dub": _has_ru_dub(fmts)}


def has_audio_stream(path):
    if not shutil.which("ffprobe"):
        return True
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a",
                        "-show_entries", "stream=codec_type", "-of", "csv=p=0", path],
                       capture_output=True, text=True)
    return "audio" in r.stdout


def _download(url, kind, height, outdir, lang="o"):
    last = None
    for clients in _attempts(url):
        try:
            return _download_once(url, kind, height, outdir, clients, lang)
        except Exception as e:
            last = e
            log.warning("download attempt failed (%s): %s", clients, ANSI.sub("", str(e))[:200])
    raise last


def _download_once(url, kind, height, outdir, clients, lang="o"):
    o = _opts(url)
    o["concurrent_fragment_downloads"] = 8   # fetch DASH/HLS fragments in parallel
    o["http_chunk_size"] = 10 * 1024 * 1024  # ranged chunks: avoids YouTube's single-stream throttling
    if clients:
        o["extractor_args"] = {"youtube": {"player_client": clients}}
    o.update({"noplaylist": True, "outtmpl": os.path.join(outdir, "%(title).80B.%(ext)s"),
              "windowsfilenames": True})
    if kind == "audio":
        o["format"] = "ba[language^=ru]" if lang == "r" else "bestaudio/best"
        o["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                                "preferredquality": "192"}]
    else:
        h = int(height)
        if lang == "r":  # strict: never silently fall back to the original track
            o["format"] = (f"bv*[height<={h}][vcodec^=avc1][ext=mp4]+ba[language^=ru][ext=m4a]/"
                           f"bv*[height<={h}][ext=mp4]+ba[language^=ru][ext=m4a]/"
                           f"bv*[height<={h}]+ba[language^=ru]")
        else:
            o["format"] = (f"bv*[height<={h}][vcodec^=avc1][ext=mp4]+ba[ext=m4a]/"
                           f"bv*[height<={h}][vcodec^=avc1]+ba/"
                           f"bv*[height<={h}][ext=mp4]+ba[ext=m4a]/bv*[height<={h}]+ba/"
                           f"b[height<={h}]/b")
        o["merge_output_format"] = "mp4"
    with yt_dlp.YoutubeDL(o) as y:
        y.download([url])
    files = [f for f in glob.glob(os.path.join(outdir, "*")) if not f.endswith((".part", ".ytdl"))]
    if not files:
        raise DownloadError("no file")
    path = max(files, key=os.path.getsize)
    if os.path.getsize(path) == 0:
        raise DownloadError("empty file")
    if kind == "video" and not has_audio_stream(path):
        raise DownloadError("no audio stream in result")
    return path


async def download(url, kind, height, outdir, lang="o"):
    yt = detect(url) == "youtube"
    tried_piped = False
    if yt and _yt_known_blocked():
        tried_piped = True
        try:
            return await piped_download(url, kind, height, outdir, lang)
        except Exception as pe:
            log.warning("piped fallback (download) failed: %s", str(pe)[:200])
    try:
        if yt:
            async with _yt_sem:
                await asyncio.sleep(0.4)
                return await asyncio.get_running_loop().run_in_executor(
                    None, _download, url, kind, height, outdir, lang)
        return await asyncio.get_running_loop().run_in_executor(
            None, _download, url, kind, height, outdir, lang)
    except Exception as e:
        msg = ANSI.sub("", str(e))[:300]
        if yt and _blocked(msg):
            _mark_blocked()
        if yt and not tried_piped:
            try:
                return await piped_download(url, kind, height, outdir, lang)
            except Exception as pe:
                log.warning("piped fallback (download) failed: %s", str(pe)[:200])
        if _blocked(msg):
            raise BlockedError(msg) from e
        raise


def _split(path, limit):
    import math
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "csv=p=0", path], capture_output=True, text=True)
    dur = float(r.stdout.strip() or 0)
    size = os.path.getsize(path)
    if dur <= 0:
        raise DownloadError("cannot split: unknown duration")
    parts = math.ceil(size / (limit * 0.85))
    seg = max(int(dur / parts) + 1, 1)
    base = os.path.dirname(path)
    out = os.path.join(base, "part_%03d.mp4")
    subprocess.run(["ffmpeg", "-y", "-i", path, "-map", "0", "-c", "copy", "-f", "segment",
                    "-segment_time", str(seg), "-reset_timestamps", "1", out],
                   check=True, capture_output=True)
    files = sorted(glob.glob(os.path.join(base, "part_*.mp4")))
    os.remove(path)
    if not files or any(os.path.getsize(f) > limit for f in files):
        raise DownloadError("split parts exceed limit")
    return files


async def split(path, limit):
    return await asyncio.get_running_loop().run_in_executor(None, _split, path, limit)


def _gallery(url, outdir):
    cmd = ["gallery-dl", "-q", "-R", "1", "--http-timeout", "20", "-D", outdir, "--range", "1-10"]
    if config.COOKIES_FILE and os.path.exists(config.COOKIES_FILE):
        cmd += ["--cookies", config.COOKIES_FILE]
    if config.PROXY_URL and detect(url) == "instagram":
        cmd += ["--proxy", config.PROXY_URL]
    cmd.append(url)
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=150)
    files = sorted(f for f in glob.glob(os.path.join(outdir, "*"))
                   if os.path.isfile(f) and os.path.getsize(f) > 0)
    if not files:
        log.warning("gallery-dl failed: %s", ANSI.sub("", (r.stderr or r.stdout))[:300])
        raise DownloadError("gallery-dl: no files")
    return files


async def gallery(url, outdir):
    return await asyncio.get_running_loop().run_in_executor(None, _gallery, url, outdir)


def diagnose_youtube(url):
    """Admin diagnostics: versions, PO-token provider, and the exact failing stage."""
    import tempfile
    import urllib.request
    from importlib import metadata
    out = [f"yt-dlp: {yt_dlp.version.__version__}"]
    try:
        out.append(f"PO-плагин: ✅ {metadata.version('bgutil-ytdlp-pot-provider')}")
    except Exception:
        out.append("PO-плагин: ❌ не установлен")
    try:
        urllib.request.urlopen("http://127.0.0.1:4416/ping", timeout=3).read()
        out.append("PO-сервер (порт 4416): ✅ отвечает")
    except Exception:
        out.append("PO-сервер (порт 4416): ❌ не отвечает")
    out.append(f"Прокси: {'✅ ' + config.PROXY_URL.split('@')[-1] if config.PROXY_URL else 'нет'}")
    out.append(f"Cookies: {'✅' if config.COOKIES_FILE else 'нет'}")
    for clients in (None, YT_ALT_CLIENTS):
        name = "стандартные клиенты" if clients is None else "запасные клиенты"
        o = _opts()
        o["noplaylist"] = True
        if clients:
            o["extractor_args"] = {"youtube": {"player_client": clients}}
        try:
            with yt_dlp.YoutubeDL(o) as y:
                info = y.extract_info(url, download=False)
        except Exception as e:
            out.append(f"{name}: ❌ этап metadata/форматы — {ANSI.sub('', str(e))[:150]}")
            continue
        hs = sorted({f["height"] for f in info.get("formats", []) if _is_video(f)})
        out.append(f"{name}: ✅ metadata, форматы: {hs or '—'}")
        tr = sorted({f"{f.get('language')}|{str(f.get('format_note'))[:40]}" for f in info.get("formats", [])
                     if f.get("acodec") not in (None, "none")})
        out.append(f"{name}: дорожки: {'; '.join(tr[:6]) or '—'}")
        d = tempfile.mkdtemp(dir=config.TMP_DIR if os.path.isdir(config.TMP_DIR) else None)
        try:
            o2 = {**o, "format": "worstaudio/worst", "outtmpl": os.path.join(d, "t.%(ext)s")}
            with yt_dlp.YoutubeDL(o2) as y:
                y.download([url])
            out.append(f"{name}: ✅ поток скачивается")
        except Exception as e:
            out.append(f"{name}: ❌ этап скачивания потока — {ANSI.sub('', str(e))[:150]}")
        finally:
            shutil.rmtree(d, ignore_errors=True)
    return out


# ---------------------------------------------------------------------------
# Free fallback for YouTube: public Piped instances fetch the streams from
# their own IPs. Unreliable by nature (instances come and go) - tried only
# after yt-dlp has failed.
# ---------------------------------------------------------------------------
import aiohttp

PIPED_LIST_URL = "https://piped-instances.kavin.rocks/"
_VID_RE = re.compile(r"(?:youtu\.be/|[?&]v=|/shorts/|/embed/|/live/)([\w-]{11})")


def video_id(url):
    m = _VID_RE.search(url)
    if not m:
        raise DownloadError("no video id")
    return m.group(1)


STATIC_PIPED = [
    "https://pipedapi.kavin.rocks", "https://pipedapi-libre.kavin.rocks",
    "https://piped-api.privacy.com.de", "https://pipedapi.adminforge.de", "https://api.piped.yt",
    "https://pipedapi.drgns.space", "https://pipedapi.owo.si", "https://pipedapi.ducks.party",
    "https://piped-api.codespace.cz", "https://pipedapi.reallyaweso.me",
    "https://api.piped.private.coffee", "https://pipedapi.darkness.services",
    "https://pipedapi.orangenet.cc", "https://pipedapi.leptons.xyz", "https://pipedapi.nosebs.ru",
]
_bases_cache = (0.0, [])
_piped_cache = {}  # video id -> (timestamp, streams json)


async def _piped_bases(session):
    global _bases_cache
    if time.time() - _bases_cache[0] < 600 and _bases_cache[1]:
        return _bases_cache[1]
    bases = []
    try:
        async with session.get(PIPED_LIST_URL, timeout=aiohttp.ClientTimeout(total=6)) as r:
            data = await r.json(content_type=None)
        bases = [i["api_url"] for i in data if i.get("api_url")][:8]
    except Exception as e:
        log.warning("piped instance list failed: %s", e)
    for b in STATIC_PIPED:                # built-in list: works even if the live list is down
        if b not in bases:
            bases.append(b)
    _bases_cache = (time.time(), bases)
    return bases


async def _piped_try(session, base, vid):
    async with session.get(f"{base.rstrip('/')}/streams/{vid}",
                           timeout=aiohttp.ClientTimeout(total=8)) as r:
        if r.status != 200:
            raise DownloadError(f"http {r.status}")
        d = await r.json(content_type=None)
    if not (d.get("videoStreams") or d.get("audioStreams")):
        raise DownloadError("empty")
    d["_base"] = base
    return d


async def piped_streams(vid, exclude=()):
    """Ask all Piped instances at once and take the first good answer (cached for 10 min)."""
    c = _piped_cache.get(vid)
    if c and time.time() - c[0] < 600 and c[1]["_base"] not in exclude:
        return c[1]
    async with aiohttp.ClientSession() as s:
        bases = [b for b in await _piped_bases(s) if b not in exclude]
        tasks = [asyncio.create_task(_piped_try(s, b, vid)) for b in bases]
        try:
            for fut in asyncio.as_completed(tasks):
                try:
                    d = await fut
                except Exception:
                    continue
                _piped_cache[vid] = (time.time(), d)
                return d
        finally:
            for t in tasks:
                t.cancel()
    raise DownloadError("piped: no working instance")


def _is_dub(a):
    t = str(a.get("audioTrackType") or "").upper()
    return t.startswith("DUB") or "dub" in str(a.get("audioTrackName") or "").lower()


def _is_ru(a):
    loc = str(a.get("audioTrackLocale") or "").lower()
    tid = str(a.get("audioTrackId") or "").lower()
    name = str(a.get("audioTrackName") or "").lower()
    return loc.startswith("ru") or tid.startswith("ru") or "russian" in name or "русск" in name


def pick_audio(auds, lang):
    if lang == "r":
        c = [a for a in auds if _is_dub(a) and _is_ru(a)]
        if not c:
            raise DownloadError("piped: no russian track")
    else:
        c = [a for a in auds if not _is_dub(a)] or auds
    return max(c, key=lambda a: a.get("bitrate", 0))


def _is_mp4(v):
    return str(v.get("mimeType", "")).startswith("video/mp4") and (v.get("height") or 0) >= 144


def _is_avc(v):
    t = (str(v.get("codec") or "") + " " + str(v.get("mimeType") or "")).lower()
    return "avc1" in t or "h264" in t


def select_video(streams, height):
    """Streams of the best height <= requested, H.264 preferred (iOS can save only H.264 reliably)."""
    vids = [v for v in streams if _is_mp4(v) and v["height"] <= int(height)]
    vids = [v for v in vids if _is_avc(v)] or vids
    if not vids:
        raise DownloadError("piped: no video stream")
    best_h = max(v["height"] for v in vids)
    return [v for v in vids if v["height"] == best_h]


async def piped_info(url):
    d = await piped_streams(video_id(url))
    mp4 = [v for v in d.get("videoStreams", []) if _is_mp4(v)]
    heights = sorted({v["height"] for v in ([v for v in mp4 if _is_avc(v)] or mp4)})
    if not heights:
        raise DownloadError("piped: no mp4 streams")
    return {"title": d.get("title") or "", "uploader": d.get("uploader") or "",
            "duration": d.get("duration"), "thumbnail": d.get("thumbnailUrl"),
            "heights": heights, "photos": [], "has_audio": bool(d.get("audioStreams")),
            "ru_dub": any(_is_dub(a) and _is_ru(a) for a in d.get("audioStreams", []))}


CHUNK = 4 << 20   # 4 MB parts
PARALLEL = 8      # parallel connections per file


async def _fetch_single(session, url, path):
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=None, sock_read=25)) as r:
        if r.status != 200:
            raise DownloadError(f"stream http {r.status}")
        with open(path, "wb") as f:
            async for chunk in r.content.iter_chunked(1 << 20):
                f.write(chunk)


async def _fetch_ranged(session, url, path, total):
    with open(path, "wb") as f:
        f.truncate(total)
    f = open(path, "r+b")
    sem = asyncio.Semaphore(PARALLEL)

    async def part(start):
        end = min(start + CHUNK, total) - 1
        async with sem:
            for attempt in range(3):
                try:
                    async with session.get(url, headers={"Range": f"bytes={start}-{end}"},
                                           timeout=aiohttp.ClientTimeout(total=60, sock_read=20)) as r:
                        if r.status != 206:
                            raise DownloadError(f"range http {r.status}")
                        data = await r.read()
                    if len(data) != end - start + 1:
                        raise DownloadError("short chunk")
                    f.seek(start)
                    f.write(data)
                    return
                except Exception:
                    if attempt == 2:
                        raise
                    await asyncio.sleep(0.3)

    tasks = [asyncio.create_task(part(o)) for o in range(0, total, CHUNK)]
    try:
        await asyncio.gather(*tasks)
    except Exception:
        for t in tasks:
            t.cancel()
        raise
    finally:
        f.close()


async def _fetch(session, url, path):
    """Download one stream: many parallel ranged connections when the server allows, else one stream."""
    total = None
    try:
        async with session.get(url, headers={"Range": "bytes=0-0"},
                               timeout=aiohttp.ClientTimeout(total=15)) as r:
            if r.status == 206:
                total = int(r.headers.get("Content-Range", "").rsplit("/", 1)[-1])
    except Exception:
        total = None
    if total and total > 2 * CHUNK:
        try:
            await _fetch_ranged(session, url, path, total)
            return
        except Exception as e:
            log.warning("ranged download failed (%s), using single stream", str(e)[:100])
    await _fetch_single(session, url, path)
    if os.path.getsize(path) == 0:
        raise DownloadError("empty stream")


async def _ffmpeg(*args):
    p = await asyncio.create_subprocess_exec("ffmpeg", "-y", "-loglevel", "error", *args,
                                             stdout=asyncio.subprocess.DEVNULL,
                                             stderr=asyncio.subprocess.PIPE)
    _, err = await p.communicate()
    if p.returncode != 0:
        raise DownloadError("ffmpeg: " + err.decode(errors="ignore")[:200])


async def piped_download(url, kind, height, outdir, lang="o"):
    vid, exclude, last = video_id(url), set(), None
    for _ in range(3):
        d = await piped_streams(vid, exclude)
        try:
            return await _piped_download_from(d, kind, height, outdir, lang)
        except Exception as e:
            last = e
            exclude.add(d["_base"])
            _piped_cache.pop(vid, None)
            log.warning("piped %s failed, trying another: %s", d["_base"], str(e)[:150])
    raise last


async def _piped_download_from(d, kind, height, outdir, lang):
    name = re.sub(r'[\\/:*?"<>|]+', " ", d.get("title") or "video").strip()[:80] or "video"
    all_auds = d.get("audioStreams", [])
    auds = [a for a in all_auds if str(a.get("mimeType", "")).startswith("audio/mp4")] or all_auds
    if lang == "r" and not any(_is_dub(a) and _is_ru(a) for a in auds):
        auds = all_auds  # a Russian track may exist in another container
    async with aiohttp.ClientSession() as s:
        aud_path = os.path.join(outdir, "a.m4a")
        if kind == "audio":
            if not auds:
                raise DownloadError("piped: no audio")
            await _fetch(s, pick_audio(auds, lang)["url"], aud_path)
            out = os.path.join(outdir, name + ".mp3")
            await _ffmpeg("-i", aud_path, "-vn", "-b:a", "192k", out)
            os.remove(aud_path)
            return out
        cand = select_video(d.get("videoStreams", []), height)
        combined = [v for v in cand if not v.get("videoOnly")]
        out = os.path.join(outdir, name + ".mp4")
        if combined:
            await _fetch(s, max(combined, key=lambda v: v.get("bitrate", 0))["url"], out)
        else:
            if not auds:
                raise DownloadError("piped: no audio to merge")
            vpath = os.path.join(outdir, "v.mp4")
            await asyncio.gather(
                _fetch(s, max(cand, key=lambda v: v.get("bitrate", 0))["url"], vpath),
                _fetch(s, pick_audio(auds, lang)["url"], aud_path))
            await _ffmpeg("-i", vpath, "-i", aud_path, "-c", "copy", "-movflags", "+faststart", out)
            os.remove(vpath)
            os.remove(aud_path)
    if kind == "video" and not has_audio_stream(out):
        raise DownloadError("piped: result has no audio")
    return out


def probe_video(path):
    """Return (display_width, display_height, duration_s) so Telegram does not guess the aspect."""
    import json
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height,sample_aspect_ratio:stream_tags=rotate:stream_side_data=rotation"
             ":format=duration", "-of", "json", path],
            capture_output=True, text=True, timeout=30)
        d = json.loads(r.stdout)
        st = d["streams"][0]
        w, h = int(st["width"]), int(st["height"])
        try:
            a, b = (int(x) for x in (st.get("sample_aspect_ratio") or "1:1").split(":"))
            if a > 0 and b > 0 and a != b:
                w = round(w * a / b)
        except Exception:
            pass
        rot = 0
        for sd in st.get("side_data_list") or []:
            if "rotation" in sd:
                rot = int(float(sd["rotation"]))
        if not rot and (st.get("tags") or {}).get("rotate"):
            rot = int(st["tags"]["rotate"])
        if abs(rot) % 180 == 90:
            w, h = h, w
        return w, h, int(float((d.get("format") or {}).get("duration") or 0))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# "Save to gallery" on iPhone needs: H.264 + AAC, yuv420p, regular (non-fragmented) MP4 with the
# index at the start. Anything else is remuxed (fast) or re-encoded (only if really necessary).
# ---------------------------------------------------------------------------
def _streams(path):
    import json
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                        "stream=codec_type,codec_name,pix_fmt,width,height", "-of", "json", path],
                       capture_output=True, text=True, timeout=60)
    return json.loads(r.stdout).get("streams", [])


def make_ios_friendly(path):
    try:
        st = _streams(path)
        v = next((x for x in st if x.get("codec_type") == "video"), None)
        a = next((x for x in st if x.get("codec_type") == "audio"), None)
        if not v:
            return path
        ok_v = v.get("codec_name") == "h264" and v.get("pix_fmt") in ("yuv420p", "yuvj420p")
        ok_a = a is None or a.get("codec_name") == "aac"
        out = os.path.splitext(path)[0] + "_ios.mp4"
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", path, "-map", "0:v:0"]
        if a:
            cmd += ["-map", "0:a:0"]
        cmd += ["-c:v", "copy"] if ok_v else ["-c:v", "libx264", "-preset", "veryfast",
                                               "-crf", "23", "-pix_fmt", "yuv420p"]
        if a:
            cmd += ["-c:a", "copy"] if ok_a else ["-c:a", "aac", "-b:a", "160k"]
        cmd += ["-movflags", "+faststart", out]
        subprocess.run(cmd, check=True, capture_output=True, timeout=3600)
        if os.path.getsize(out) == 0:
            raise DownloadError("empty result")
        if os.path.abspath(out) != os.path.abspath(path):
            os.remove(path)
        return out
    except Exception as e:
        log.warning("ios_friendly failed, sending original: %s", str(e)[:200])
        return path


def make_photo_friendly(path):
    """Telegram sends a photo as a real photo (and the gallery can save it) only for sane JPEG/PNG."""
    try:
        ext = os.path.splitext(path)[1].lower()
        st = next((x for x in _streams(path) if x.get("codec_type") == "video"), {})
        w, h = int(st.get("width") or 0), int(st.get("height") or 0)
        size = os.path.getsize(path)
        need = (ext not in (".jpg", ".jpeg", ".png") or size > 9 * 1024 * 1024
                or w + h > 9500 or (min(w, h) and max(w, h) / min(w, h) > 18))
        if not need:
            return path
        out = os.path.splitext(path)[0] + "_tg.jpg"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", path, "-frames:v", "1", "-vf",
                        "scale='min(2560,iw)':'min(2560,ih)':force_original_aspect_ratio=decrease",
                        "-q:v", "2", out], check=True, capture_output=True, timeout=120)
        return out
    except Exception as e:
        log.warning("photo_friendly failed, sending original: %s", str(e)[:200])
        return path


async def ios_friendly(path):
    return await asyncio.get_running_loop().run_in_executor(None, make_ios_friendly, path)


async def photo_friendly(path):
    return await asyncio.get_running_loop().run_in_executor(None, make_photo_friendly, path)
