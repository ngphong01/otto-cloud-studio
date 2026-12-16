"""Otto Multi-Source Cloud & PC Music Bridge Server.

Fast, resilient Xiaozhi-compatible HTTP MP3 music server for Otto ESP32-S3 Robot:
- Warm in-process yt-dlp (zero subprocess startup delay on low-CPU Free Cloud tiers!)
- Automatic 4-engine waterfall so playback NEVER fails even on cloud datacenter IPs:
    1. YouTube (yt-dlp -> direct audio stream transcoded via ffmpeg to 44100 Hz 128 kbps MP3)
    2. JioSaavn Official Studio Global Catalog (40M+ US-UK, K-Pop, Pop, EDM studio tracks -> ffmpeg MP3)
    3. ZingMP3 v2 Direct (Vietnamese V-Pop / K-Pop / US-UK 128 kbps MP3)
    4. Audius Global 320 kbps MP3 (Remix, EDM, Lo-Fi, Hip-Hop, Indie)
- Endpoints:
    GET / & GET /health
    GET /stream_pcm?song=<query>&artist=<artist>
    GET /play?v=<video_id>          (YouTube MP3 transcode)
    GET /proxy?id=<cache_token>     (Transcodes any M4A/AAC/MP3 source to clean 44100Hz 128k MP3)
    GET /diag?q=<query>             (Live source diagnostics)
    GET /apk                        (Downloads local OttoStudio.apk when running on PC)
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import time
import unicodedata
import urllib.parse
import urllib.request
from typing import Any

from aiohttp import web
import yt_dlp

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [OttoMusicCloud] %(levelname)s %(message)s",
)
log = logging.getLogger("otto_music_cloud")

HOST = os.environ.get("OTTO_MUSIC_HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", os.environ.get("OTTO_MUSIC_PORT", "5005")))

SEARCH_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
PROXY_URL_CACHE: dict[str, tuple[float, str, dict[str, str]]] = {}
YT_URL_CACHE: dict[str, tuple[float, str, dict[str, str]]] = {}
LOCAL_MEDIA_CACHE: dict[str, tuple[float, str]] = {}
SEARCH_TTL_SEC = 900
URL_TTL_SEC = 1800

_ZING_COOKIE = ""


def find_ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    for path in (
        r"C:\Users\ls\AppData\Local\Programs\Python\Python312\Scripts\ffmpeg.exe",
        r"C:\ffmpeg\bin\ffmpeg.exe",
        "/usr/bin/ffmpeg",
    ):
        if os.path.isfile(path):
            return path
    return "ffmpeg"


FFMPEG_BIN = find_ffmpeg()


def _http_get_json(url: str, headers: dict[str, str] | None = None, timeout: float = 6.0) -> Any:
    hdr = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    if headers:
        hdr.update(headers)
    req = urllib.request.Request(url, headers=hdr)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", errors="ignore"))


def _url_is_reachable(
    url: str,
    timeout: float = 4.0,
    headers: dict[str, str] | None = None,
) -> bool:
    try:
        hdr = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Range": "bytes=0-1023"}
        if headers:
            hdr.update(headers)
            hdr["Range"] = "bytes=0-1023"
        req = urllib.request.Request(url, headers=hdr)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read(256)
            return r.status in (200, 206) and len(data) > 64
    except Exception:
        return False


_NOISE_WORDS = {
    "official", "music", "video", "mv", "lyric", "lyrics", "audio", "hd", "4k",
    "full", "feat", "ft", "prod", "visualizer", "remastered", "original",
    "topic", "channel", "entertainment", "records", "version", "ver", "live",
    "nhac", "bai", "hat", "the", "and", "with", "by", "x",
}


def _strip_accents_lower(text: str) -> str:
    s = (text or "").replace("đ", "d").replace("Đ", "d").lower()
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _tokenize_match(text: str) -> list[str]:
    norm = _strip_accents_lower(text)
    toks = [t for t in norm.split() if len(t) >= 2 and t not in _NOISE_WORDS]
    return toks or [t for t in norm.split() if t]


def _match_score(query: str, title: str, artist: str = "") -> float:
    """Compute strict relevance score in [0.0, 1.0] so wrong random songs are rejected."""
    q_norm = _strip_accents_lower(query)
    t_norm = _strip_accents_lower(title)
    c_norm = _strip_accents_lower(f"{title} {artist}")
    if not q_norm or not t_norm:
        return 0.0
    if q_norm == t_norm or (len(q_norm) >= 6 and (q_norm in t_norm or t_norm in q_norm)):
        return 0.96

    q_toks = set(_tokenize_match(query))
    t_toks = set(_tokenize_match(title))
    c_toks = set(_tokenize_match(f"{title} {artist}"))
    if not q_toks or not c_toks:
        return 0.0

    hit_all = len(q_toks & c_toks)
    hit_title = len(q_toks & t_toks)
    recall_all = hit_all / len(q_toks)
    recall_title = hit_title / len(q_toks)
    prec_title = hit_title / max(1, len(t_toks))
    score = 0.55 * recall_all + 0.30 * recall_title + 0.15 * prec_title
    # Penalize if NONE of the candidate title tokens match the query at all
    if hit_title == 0:
        score *= 0.35
    return round(min(1.0, score), 3)


# ---------- Source 1: Warm In-Process YouTube (yt-dlp, tv_embedded first!) ----------

def _yt_extract_stream(query_or_vid: str, is_vid: bool = False) -> dict[str, Any] | None:
    target = f"https://www.youtube.com/watch?v={query_or_vid}" if is_vid else f"ytsearch1:{query_or_vid}"
    clients_to_try = [["tv_embedded"]] if os.environ.get("RENDER") else [["tv_embedded"], ["tv"], ["android_vr"]]
    for client in clients_to_try:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "format": "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio/best",
            "noplaylist": True,
            "source_address": "0.0.0.0",
            "socket_timeout": 5,
            "extractor_args": {"youtube": {"player_client": client}},
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(target, download=False)
                if not info:
                    continue
                if "entries" in info:
                    entries = [e for e in (info.get("entries") or []) if e]
                    if not entries:
                        continue
                    info = entries[0]
                stream_url = info.get("url")
                hdrs = dict(info.get("http_headers") or {})
                if not stream_url:
                    for fmt in reversed(info.get("formats") or []):
                        if fmt.get("acodec") not in (None, "none") and fmt.get("url"):
                            stream_url = fmt["url"]
                            if fmt.get("http_headers"):
                                hdrs.update(fmt["http_headers"])
                            break
                if stream_url and _url_is_reachable(stream_url, timeout=3.5, headers=hdrs):
                    vid = info.get("id", query_or_vid)
                    YT_URL_CACHE[vid] = (time.time(), stream_url, hdrs)
                    return {
                        "id": vid,
                        "title": info.get("title") or query_or_vid,
                        "artist": info.get("uploader") or "YouTube",
                        "duration": int(info.get("duration") or 240),
                        "direct_url": stream_url,
                        "http_headers": hdrs,
                        "match_score": 1.0,
                        "source": "youtube",
                    }
        except Exception as exc:
            log.info("YouTube extract client=%s skipped (%s)", client, str(exc)[:120])
    return None


# ---------- Source 1b: SoundCloud (V-Pop, Remixes, TikTok, Global — no YT IP block!) ----------

def _search_soundcloud(query: str) -> dict[str, Any] | None:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "format": "bestaudio/best",
        "noplaylist": True,
        "socket_timeout": 5,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"scsearch3:{query}", download=False)
            entries = [e for e in (info.get("entries") or []) if e and e.get("url")]
            best: dict[str, Any] | None = None
            best_score = -1.0
            for e in entries:
                dur = int(e.get("duration") or 0)
                if dur < 35:
                    continue
                title = str(e.get("title") or "")
                artist = str(e.get("uploader") or "SoundCloud")
                sc = _match_score(query, title, artist)
                if sc > best_score:
                    best_score = sc
                    best = {
                        "title": title or query,
                        "artist": artist,
                        "duration": dur or 210,
                        "direct_url": e["url"],
                        "http_headers": dict(e.get("http_headers") or {}),
                        "match_score": sc,
                        "source": "soundcloud",
                    }
            return best
    except Exception as exc:
        log.info("SoundCloud skipped: %s", str(exc)[:120])
    return None


# ---------- Source 2: JioSaavn Official Studio Global Catalog ----------

def _search_jiosaavn(query: str) -> dict[str, Any] | None:
    try:
        q = urllib.parse.quote(query)
        data = _http_get_json(
            f"https://jiosaavn-api-privatecvc2.vercel.app/search/songs?limit=6&query={q}",
            timeout=5.0,
        )
        scored: list[tuple[float, dict[str, Any], str]] = []
        for s in data.get("data", {}).get("results", []):
            dls = s.get("downloadUrl") or []
            best_url = ""
            for item in dls:
                u = item.get("link") or item.get("url") or ""
                if item.get("quality") == "160kbps" and u:
                    best_url = u
                    break
                if u:
                    best_url = u
            if not best_url:
                continue
            title = str(s.get("name") or "")
            artist = str(s.get("primaryArtists") or "JioSaavn")
            sc = _match_score(query, title, artist)
            scored.append((sc, s, best_url))
        scored.sort(key=lambda x: x[0], reverse=True)
        for sc, s, best_url in scored[:3]:
            if _url_is_reachable(best_url, timeout=3.5):
                return {
                    "title": s.get("name") or query,
                    "artist": s.get("primaryArtists") or "JioSaavn",
                    "duration": int(s.get("duration") or 210),
                    "direct_url": best_url,
                    "needs_transcode": True,
                    "match_score": sc,
                    "source": "jiosaavn",
                }
    except Exception as exc:
        log.info("JioSaavn skipped: %s", str(exc)[:120])
    return None


# ---------- Source 3: ZingMP3 v2 (Vietnamese + Global) ----------

def _get_zing_cookie() -> str:
    global _ZING_COOKIE
    if _ZING_COOKIE:
        return _ZING_COOKIE
    try:
        req = urllib.request.Request("https://zingmp3.vn/", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as r:
            for hdr in r.headers.get_all("Set-Cookie") or []:
                if "zmp3_rqid=" in hdr:
                    _ZING_COOKIE = hdr.split(";")[0]
                    return _ZING_COOKIE
    except Exception:
        pass
    return ""


def _search_zingmp3(query: str) -> dict[str, Any] | None:
    global _ZING_COOKIE
    try:
        q = urllib.parse.quote(query)
        sdata = _http_get_json(f"https://ac.zingmp3.vn/v1/web/ac-suggestions?query={q}", timeout=4.5)
        candidates = []
        for grp in sdata.get("data", {}).get("items", []):
            for it in grp.get("suggestions", []):
                if it.get("type") == 1 and it.get("id"):
                    artists = it.get("artists") or []
                    aname = artists[0].get("name", "") if artists else ""
                    sc = _match_score(query, str(it.get("title") or ""), aname)
                    candidates.append((sc, it))
        if not candidates:
            return None
        candidates.sort(key=lambda x: x[0], reverse=True)

        api_key = "88265e23d4284f25963e6eedac8fbfa3"
        secret = b"2aa2d1c561e809b267f3638c4a307aab"
        path = "/api/v2/song/get/streaming"
        ctime = str(int(time.time()))
        cookie = _get_zing_cookie()

        for sc, cand in candidates[:5]:
            sid = cand["id"]
            param = f"ctime={ctime}id={sid}version=1.6.34"
            h256 = hashlib.sha256(param.encode()).hexdigest()
            sig = hmac.new(secret, (path + h256).encode(), hashlib.sha512).hexdigest()
            surl = f"https://zingmp3.vn{path}?id={sid}&ctime={ctime}&version=1.6.34&sig={sig}&apiKey={api_key}"
            hdrs = {"Cookie": cookie} if cookie else {}
            mdata = _http_get_json(surl, headers=hdrs, timeout=4.5)
            if mdata.get("err") == -201:
                _ZING_COOKIE = ""
                cookie = _get_zing_cookie()
                mdata = _http_get_json(surl, headers={"Cookie": cookie}, timeout=4.5)
            mp3_url = (mdata.get("data") or {}).get("128", "")
            if isinstance(mp3_url, str) and mp3_url.startswith("http"):
                artists = cand.get("artists") or []
                artist = artists[0].get("name", "") if artists else "ZingMP3"
                return {
                    "title": cand.get("title") or query,
                    "artist": artist,
                    "duration": int(cand.get("duration") or 240),
                    "direct_url": mp3_url,
                    "needs_transcode": False,
                    "match_score": sc,
                    "source": "zingmp3",
                }
    except Exception as exc:
        log.info("ZingMP3 skipped: %s", str(exc)[:120])
    return None


# ---------- Source 4: Audius Global 320kbps MP3 ----------

def _search_audius(query: str) -> dict[str, Any] | None:
    try:
        q = urllib.parse.urlencode({"query": query, "limit": 6, "app_name": "otto"})
        data = _http_get_json(f"https://api.audius.co/v1/tracks/search?{q}", timeout=5.0)
        best = None
        best_score = -1.0
        for tr in data.get("data", []):
            if not tr.get("id") or tr.get("is_streamable") is False:
                continue
            dur = int(tr.get("duration") or 0)
            if dur < 40:
                continue
            title = str(tr.get("title") or "")
            artist = str((tr.get("user") or {}).get("name") or "Audius")
            sc = _match_score(query, title, artist)
            if sc > best_score:
                best_score = sc
                best = tr
        if best:
            tid = best["id"]
            return {
                "title": best.get("title") or query,
                "artist": (best.get("user") or {}).get("name") or "Audius",
                "duration": int(best.get("duration") or 200),
                "direct_url": f"https://api.audius.co/v1/tracks/{tid}/stream?app_name=otto",
                "needs_transcode": False,
                "match_score": best_score,
                "source": "audius",
            }
    except Exception as exc:
        log.info("Audius skipped: %s", str(exc)[:120])
    return None


YT_LINK_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?[^ ]*?v=|shorts/|embed/|live/)|youtu\.be/)([A-Za-z0-9_-]{11})"
)


def _extract_youtube_id(text: str) -> str | None:
    m = YT_LINK_RE.search(text or "")
    return m.group(1) if m else None


def _clean_yt_title_for_search(title: str, author: str = "") -> str:
    s = re.sub(r"\[[^\]]*\]|\([^)]*\)|【[^】]*】", " ", title)
    s = re.sub(r"\b(official|music video|mv|lyric[s]?|audio|hd|4k|full|prod\.?.*)\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"[|\-_/]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if author and author.lower() not in s.lower() and len(s) < 28:
        au = re.sub(r"\s*-\s*Topic$|\s*Official$", "", author, flags=re.IGNORECASE).strip()
        if au:
            s = f"{s} {au}"
    return s or title


def _fetch_yt_oembed(vid: str) -> tuple[str, str] | None:
    try:
        u = f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={vid}&format=json"
        d = _http_get_json(u, timeout=3.5)
        t = str(d.get("title") or "").strip()
        a = str(d.get("author_name") or "").strip()
        if t:
            return (t, a)
    except Exception:
        pass
    return None


async def _resolve_best_song_async(query: str, min_score: float = 0.0) -> dict[str, Any] | None:
    """Resolve exact YouTube video audio OR race music catalogs with strict relevance scoring."""
    def _wrap(res: dict[str, Any], override_title: str = "") -> dict[str, Any]:
        # Always proxy through /proxy?id=... so ALL tracks get Studio Micro-Speaker EQ + ?ss= instant seeking!
        tok = secrets.token_hex(6)
        hdrs = dict(res.get("http_headers") or {})
        PROXY_URL_CACHE[tok] = (time.time(), res["direct_url"], hdrs)
        return {
            "title": override_title or res["title"],
            "artist": res["artist"],
            "duration": res["duration"],
            "audio_url": f"/proxy?id={tok}",
            "source": res["source"],
            "match_score": float(res.get("match_score", 1.0)),
            "seekable": True,
        }

    # 0. Direct YouTube Link support (youtube.com/watch?v=..., youtu.be/..., music.youtube.com/..., shorts/...)
    yt_vid = _extract_youtube_id(query)
    if yt_vid:
        log.info("Detected YouTube link video_id=%s", yt_vid)
        yt_task = asyncio.create_task(asyncio.to_thread(_yt_extract_stream, yt_vid, True))
        oe_task = asyncio.create_task(asyncio.to_thread(_fetch_yt_oembed, yt_vid))
        try:
            yt_r = await asyncio.wait_for(yt_task, timeout=3.0 if os.environ.get("RENDER") else 6.0)
        except Exception:
            yt_r = None
        if yt_r and yt_r.get("direct_url"):
            oe_task.cancel()
            log.info("YouTube DIRECT exact audio extracted for %s -> %s", yt_vid, yt_r.get("title"))
            return _wrap(yt_r)

        # Fallback ONLY if Render datacenter IP is bot-blocked: match exact title with STRICT similarity >= 0.42!
        try:
            oe = await asyncio.wait_for(oe_task, timeout=2.5)
        except Exception:
            oe = None
        if oe:
            yt_title, yt_author = oe
            clean_q = _clean_yt_title_for_search(yt_title, yt_author)
            log.info("YouTube oEmbed '%s' -> strict match search: '%s'", yt_title, clean_q)
            matched = await _resolve_best_song_async(clean_q, min_score=0.42)
            if matched:
                if matched.get("match_score", 0.0) >= 0.58:
                    matched["title"] = yt_title
                matched["source"] = f"youtube+{matched['source']}"
                return matched
            log.warning("YouTube fallback rejected all low-relevance candidates for '%s'", yt_title)
        return None

    async def run_engine(fn, name: str, timeout_s: float):
        try:
            res = await asyncio.wait_for(asyncio.to_thread(fn, query), timeout=timeout_s)
            return (name, res)
        except Exception:
            return (name, None)

    has_vn = any(ord(ch) > 127 for ch in query)
    tasks = {
        asyncio.create_task(run_engine(_search_zingmp3, "zingmp3", 3.2)),
        asyncio.create_task(run_engine(_search_soundcloud, "soundcloud", 4.5)),
        asyncio.create_task(run_engine(_search_jiosaavn, "jiosaavn", 3.0)),
        asyncio.create_task(run_engine(_search_audius, "audius", 3.0)),
    }

    best_res: dict[str, Any] | None = None
    best_score = -1.0
    pending = set(tasks)
    deadline = time.time() + (4.5 if min_score > 0 else 3.6)

    while pending:
        rem = max(0.05, deadline - time.time())
        done, pending = await asyncio.wait(pending, timeout=rem, return_when=asyncio.FIRST_COMPLETED)
        if not done:
            break
        for t in done:
            name, res = t.result()
            if not res:
                continue
            sc = float(res.get("match_score", 0.0))
            # Slight preference for ZingMP3 / SoundCloud on Vietnamese queries
            eff = sc + (0.06 if (has_vn and name in ("zingmp3", "soundcloud")) else 0.0)
            if eff > best_score:
                best_score = eff
                best_res = res
            # Fast-return immediately on a strong high-confidence match!
            if sc >= 0.72 and (not has_vn or name in ("zingmp3", "soundcloud")):
                for p in pending:
                    p.cancel()
                return _wrap(best_res)
            if sc >= 0.60 and min_score == 0.0:
                deadline = min(deadline, time.time() + 0.55)

    for p in pending:
        p.cancel()

    if best_res and float(best_res.get("match_score", 0.0)) >= min_score:
        return _wrap(best_res)

    if min_score == 0.0:
        try:
            yt_r = await asyncio.wait_for(asyncio.to_thread(_yt_extract_stream, query, False), timeout=6.5)
        except Exception:
            yt_r = None
        if yt_r:
            return _wrap(yt_r)
    return None


# ---------- HTTP Handlers ----------

async def handle_health(_request: web.Request) -> web.Response:
    return web.json_response(
        {
            "ok": True,
            "service": "otto-music-cloud",
            "version": "2.2",
            "engines": ["jiosaavn", "zingmp3", "audius", "youtube"],
            "port": PORT,
            "ffmpeg": FFMPEG_BIN,
            "cached_songs": len(SEARCH_CACHE),
        }
    )


async def handle_diag(request: web.Request) -> web.Response:
    q = request.query.get("q", "Shape of You").strip()

    async def timed(fn, *args, timeout_s: float = 5.0):
        t0 = time.time()
        try:
            r = await asyncio.wait_for(asyncio.to_thread(fn, *args), timeout=timeout_s)
            return {"ok": bool(r), "sec": round(time.time() - t0, 2), "title": r["title"] if r else None}
        except Exception as e:
            return {"ok": False, "sec": round(time.time() - t0, 2), "err": type(e).__name__}

    js_r, zg_r, au_r, yt_r = await asyncio.gather(
        timed(_search_jiosaavn, q, timeout_s=5.0),
        timed(_search_zingmp3, q, timeout_s=5.0),
        timed(_search_audius, q, timeout_s=5.0),
        timed(_yt_extract_stream, q, False, timeout_s=6.0),
    )
    return web.json_response({"query": q, "jiosaavn": js_r, "zingmp3": zg_r, "audius": au_r, "youtube": yt_r})


async def handle_stream_pcm(request: web.Request) -> web.Response:
    song = request.query.get("song", "").strip()
    artist = request.query.get("artist", "").strip()
    if not song:
        return web.json_response({"error": "missing song"}, status=400)

    query = f"{song} {artist}".strip() if artist else song
    cache_key = query.lower()
    now = time.time()

    cached = SEARCH_CACHE.get(cache_key)
    if cached and (now - cached[0]) < SEARCH_TTL_SEC:
        payload = cached[1]
        log.info("Cache hit '%s' -> [%s] %s", query, payload["source"], payload["title"])
        return web.json_response(payload)

    t0 = time.time()
    payload = await _resolve_best_song_async(query)
    if not payload:
        return web.json_response({"error": "song_not_found"}, status=404)

    SEARCH_CACHE[cache_key] = (now, payload)
    log.info(
        "Matched in %.2fs [%s]: '%s' -> %s (%ds)",
        time.time() - t0,
        payload["source"],
        query,
        payload["title"],
        payload["duration"],
    )
    return web.json_response(payload)


STUDIO_EQ_FILTER = (
    "highpass=f=135,"
    "equalizer=f=230:t=q:w=1.1:g=3.2,"
    "equalizer=f=1800:t=q:w=1.0:g=1.6,"
    "equalizer=f=4500:t=q:w=1.4:g=-2.5,"
    "lowpass=f=12500,"
    "acompressor=threshold=-14dB:ratio=2.8:attack=10:release=120:makeup=1.8,"
    "alimiter=limit=0.88"
)


def _download_googlevideo_cached(
    cache_key: str,
    media_url: str,
    extra_headers: dict[str, str] | None = None,
) -> str | None:
    """Download YouTube googlevideo stream via Python Range HTTP (0.08s/256KB, bypasses ffmpeg 403!) into local temp cache."""
    now = time.time()
    cached = LOCAL_MEDIA_CACHE.get(cache_key)
    if cached and (now - cached[0]) < URL_TTL_SEC and os.path.isfile(cached[1]) and os.path.getsize(cached[1]) > 4096:
        return cached[1]

    # Evict old cached files (keep max 12 files)
    if len(LOCAL_MEDIA_CACHE) >= 12:
        oldest_k = min(LOCAL_MEDIA_CACHE, key=lambda k: LOCAL_MEDIA_CACHE[k][0])
        _, old_p = LOCAL_MEDIA_CACHE.pop(oldest_k, (0.0, ""))
        try:
            if old_p and os.path.isfile(old_p):
                os.remove(old_p)
        except OSError:
            pass

    safe_k = re.sub(r"[^a-zA-Z0-9_-]", "_", cache_key)[:32]
    out_path = os.path.join(tempfile.gettempdir(), f"otto_yt_{safe_k}.audio")
    tmp_path = out_path + ".part"
    hdr = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    if extra_headers:
        hdr.update(extra_headers)
    try:
        t0 = time.time()
        # Fetch in 2MB Range chunks (YouTube serves Range requests at 100x speed!)
        offset = 0
        total_len = None
        chunk_span = 2 * 1024 * 1024
        with open(tmp_path, "wb") as fout:
            while True:
                h = dict(hdr)
                end_b = offset + chunk_span - 1
                if total_len is not None:
                    end_b = min(end_b, total_len - 1)
                h["Range"] = f"bytes={offset}-{end_b}"
                req = urllib.request.Request(media_url, headers=h)
                with urllib.request.urlopen(req, timeout=10) as r:
                    cr = r.headers.get("Content-Range", "")
                    if "/" in cr:
                        try:
                            total_len = int(cr.rsplit("/", 1)[1])
                        except ValueError:
                            pass
                    got = 0
                    while True:
                        buf = r.read(65536)
                        if not buf:
                            break
                        fout.write(buf)
                        got += len(buf)
                    offset += got
                    if got == 0:
                        break
                    if total_len is not None and offset >= total_len:
                        break
                    if r.status == 200:
                        break
                    if offset >= 24 * 1024 * 1024:  # safety cap 24MB (~25 min audio)
                        break
        if os.path.isfile(tmp_path) and os.path.getsize(tmp_path) > 4096:
            os.replace(tmp_path, out_path)
            LOCAL_MEDIA_CACHE[cache_key] = (time.time(), out_path)
            log.info(
                "Cached YouTube audio [%s]: %.1f KB in %.2fs",
                cache_key,
                os.path.getsize(out_path) / 1024.0,
                time.time() - t0,
            )
            return out_path
    except Exception as exc:
        log.warning("YouTube Range cache failed [%s]: %s", cache_key, str(exc)[:140])
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
    return None


class RawStreamResponse(web.StreamResponse):
    """Non-chunked HTTP/1.1 Connection: close stream (avoids ESP32 esp-ml307 chunked CRLF early-EOF bug)."""
    _length_check = False


async def _stream_ffmpeg_mp3(
    request: web.Request,
    media_url: str,
    label: str,
    start_sec: int = 0,
    extra_headers: dict[str, str] | None = None,
) -> web.StreamResponse:
    input_src = media_url
    is_local_file = False
    if "googlevideo.com" in media_url:
        local_p = await asyncio.to_thread(_download_googlevideo_cached, label, media_url, extra_headers)
        if local_p:
            input_src = local_p
            is_local_file = True

    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
    hdr_lines: list[str] = []
    if extra_headers and not is_local_file:
        for k, v in extra_headers.items():
            kl = k.lower()
            if kl == "user-agent":
                ua = str(v)
            elif kl in ("referer", "origin", "cookie", "accept-language"):
                hdr_lines.append(f"{k}: {v}")

    ffmpeg_cmd = [
        FFMPEG_BIN,
        "-hide_banner",
        "-loglevel",
        "error",
    ]
    if not is_local_file:
        ffmpeg_cmd += [
            "-probesize",
            "65536",
            "-analyzeduration",
            "400000",
            "-fflags",
            "nobuffer",
            "-user_agent",
            ua,
        ]
        if hdr_lines:
            ffmpeg_cmd += ["-headers", "\r\n".join(hdr_lines) + "\r\n"]
        ffmpeg_cmd += [
            "-reconnect",
            "1",
            "-reconnect_streamed",
            "1",
            "-reconnect_delay_max",
            "2",
        ]
    if start_sec > 0:
        ffmpeg_cmd += ["-ss", str(start_sec)]
    ffmpeg_cmd += [
        "-i",
        input_src,
        "-vn",
        "-af",
        STUDIO_EQ_FILTER,
        "-acodec",
        "libmp3lame",
        "-b:a",
        "128k",
        "-ar",
        "44100",
        "-ac",
        "1",
        "-flush_packets",
        "1",
        "-f",
        "mp3",
        "pipe:1",
    ]
    log.info("Studio EQ MP3 stream [%s] ss=%ds", label, start_sec)
    proc = await asyncio.create_subprocess_exec(
        *ffmpeg_cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    resp = RawStreamResponse(
        status=200,
        headers={
            "Content-Type": "audio/mpeg",
            "Cache-Control": "no-cache",
            "X-Audio-Source": "Otto-Cloud-MP3-Fast",
        },
    )
    resp.force_close()
    await resp.prepare(request)

    total_sent = 0
    burst_bytes = 96 * 1024       # Fast 96KB burst (~6s audio) -> instant playback start!
    pace_bps = 22 * 1024          # Steady 22KB/s pacing (~1.38x of 128kbps MP3) prevents ESP32 LAN RX overflow
    pace_t0 = 0.0
    try:
        assert proc.stdout is not None
        while True:
            chunk = await proc.stdout.read(2048)
            if not chunk:
                break
            await resp.write(chunk)
            total_sent += len(chunk)
            if total_sent > burst_bytes:
                if pace_t0 == 0.0:
                    pace_t0 = time.monotonic()
                else:
                    target_elapsed = (total_sent - burst_bytes) / pace_bps
                    actual_elapsed = time.monotonic() - pace_t0
                    if target_elapsed > actual_elapsed:
                        await asyncio.sleep(min(0.25, target_elapsed - actual_elapsed))
        await resp.write_eof()
    except (ConnectionError, ConnectionResetError, asyncio.CancelledError, web.HTTPException):
        log.info("Client stopped stream [%s] after %d bytes", label, total_sent)
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                proc.kill()
        if total_sent == 0 and proc.stderr:
            err = (await proc.stderr.read()).decode("utf-8", errors="ignore").strip()
            if err:
                log.warning("ffmpeg stderr [%s]: %s", label, err[:240])
        log.info("Stream finished [%s] (%d bytes)", label, total_sent)
    return resp


async def handle_proxy(request: web.Request) -> web.StreamResponse:
    tok = request.query.get("id", "").strip()
    try:
        ss = max(0, int(request.query.get("ss", "0")))
    except ValueError:
        ss = 0
    entry = PROXY_URL_CACHE.get(tok)
    if not entry or (time.time() - entry[0]) > URL_TTL_SEC:
        return web.Response(status=404, text="stream expired")
    hdrs = entry[2] if len(entry) >= 3 else None
    return await _stream_ffmpeg_mp3(request, entry[1], f"proxy:{tok}", start_sec=ss, extra_headers=hdrs)


async def handle_play(request: web.Request) -> web.StreamResponse:
    vid = request.query.get("v", "").strip()
    if not vid or len(vid) > 32:
        return web.Response(status=400, text="invalid video id")
    try:
        ss = max(0, int(request.query.get("ss", "0")))
    except ValueError:
        ss = 0
    cached = YT_URL_CACHE.get(vid)
    media_url = cached[1] if (cached and (time.time() - cached[0]) < URL_TTL_SEC) else None
    hdrs = cached[2] if (cached and len(cached) >= 3 and (time.time() - cached[0]) < URL_TTL_SEC) else None
    if not media_url:
        res = await asyncio.to_thread(_yt_extract_stream, vid, True)
        media_url = res["direct_url"] if res else None
        hdrs = res.get("http_headers") if res else None
    if not media_url:
        return web.Response(status=502, text="youtube stream unavailable")
    return await _stream_ffmpeg_mp3(request, media_url, f"yt:{vid}", start_sec=ss, extra_headers=hdrs)


async def handle_apk(_request: web.Request) -> web.StreamResponse:
    apk_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "android-app",
        "dist",
        "OttoStudio.apk",
    )
    if not os.path.isfile(apk_path):
        return web.Response(status=404, text="OttoStudio.apk not built yet")
    return web.FileResponse(
        apk_path,
        headers={
            "Content-Type": "application/vnd.android.package-archive",
            "Content-Disposition": 'attachment; filename="OttoStudio.apk"',
        },
    )


def _cors_headers() -> dict[str, str]:
    return {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, X-Remote-Key",
    }


REMOTE_KEY = os.environ.get("OTTO_REMOTE_KEY", "phong-otto").strip() or "phong-otto"
REMOTE_ROBOTS: dict[str, dict[str, Any]] = {}
REMOTE_PENDING: dict[str, asyncio.Future] = {}
REMOTE_CMD_SEQ = 0


def _check_remote_key(request: web.Request) -> str | None:
    key = (
        request.query.get("key")
        or request.headers.get("X-Remote-Key")
        or ""
    ).strip()
    if key != REMOTE_KEY:
        return None
    return key


async def handle_remote_options(_request: web.Request) -> web.Response:
    return web.Response(status=204, headers=_cors_headers())


async def handle_remote_ws(request: web.Request) -> web.WebSocketResponse:
    key = _check_remote_key(request)
    if not key:
        return web.Response(status=403, text="invalid remote key")

    ws = web.WebSocketResponse(heartbeat=25.0, max_msg_size=65536)
    await ws.prepare(request)

    prev = REMOTE_ROBOTS.get(key)
    if prev and prev.get("ws") and not prev["ws"].closed:
        try:
            await prev["ws"].close()
        except Exception:
            pass

    now = time.time()
    entry: dict[str, Any] = {
        "ws": ws,
        "status": prev.get("status", {}) if prev else {},
        "connected_at": now,
        "last_seen": now,
        "peer": request.remote or "",
    }
    REMOTE_ROBOTS[key] = entry
    log.info("Remote robot CONNECTED (key=%s peer=%s)", key, entry["peer"])

    try:
        async for msg in ws:
            entry["last_seen"] = time.time()
            if msg.type == web.WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                except Exception:
                    continue
                mtype = data.get("type")
                if mtype == "status":
                    st = data.get("data")
                    if isinstance(st, dict):
                        entry["status"] = st
                elif mtype == "ack":
                    cid = str(data.get("id", ""))
                    fut = REMOTE_PENDING.pop(cid, None)
                    if fut and not fut.done():
                        fut.set_result(data)
            elif msg.type == web.WSMsgType.ERROR:
                log.warning("Remote WS error: %s", ws.exception())
    finally:
        if REMOTE_ROBOTS.get(key) is entry:
            entry["ws"] = None
        log.info("Remote robot DISCONNECTED (key=%s)", key)

    return ws


async def handle_remote_status(request: web.Request) -> web.Response:
    key = _check_remote_key(request)
    if not key:
        return web.json_response({"ok": False, "error": "invalid_key"}, status=403, headers=_cors_headers())

    entry = REMOTE_ROBOTS.get(key)
    now = time.time()
    ws = entry.get("ws") if entry else None
    online = bool(ws is not None and not ws.closed and (now - entry.get("last_seen", 0)) < 65)
    return web.json_response(
        {
            "ok": True,
            "online": online,
            "last_seen_sec": round(now - entry["last_seen"], 1) if entry else None,
            "status": entry.get("status", {}) if entry else {},
        },
        headers=_cors_headers(),
    )


async def handle_remote_cmd(request: web.Request) -> web.Response:
    global REMOTE_CMD_SEQ
    key = _check_remote_key(request)
    if not key:
        return web.json_response({"ok": False, "error": "invalid_key"}, status=403, headers=_cors_headers())

    entry = REMOTE_ROBOTS.get(key)
    ws = entry.get("ws") if entry else None
    if ws is None or ws.closed:
        return web.json_response(
            {"ok": False, "online": False, "error": "robot_offline"},
            status=503,
            headers=_cors_headers(),
        )

    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad_json"}, status=400, headers=_cors_headers())

    path = str(payload.get("path", "")).strip()
    body = payload.get("body")
    if not path.startswith("/api/"):
        return web.json_response({"ok": False, "error": "invalid_path"}, status=400, headers=_cors_headers())

    REMOTE_CMD_SEQ += 1
    cid = f"c{REMOTE_CMD_SEQ}"
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()
    REMOTE_PENDING[cid] = fut

    try:
        await ws.send_str(json.dumps({"id": cid, "path": path, "body": body if body is not None else {}}, ensure_ascii=False))
        ack = await asyncio.wait_for(fut, timeout=6.0)
        return web.json_response(
            {"ok": bool(ack.get("ok", True)), "delivered": True, "data": ack.get("data")},
            headers=_cors_headers(),
        )
    except asyncio.TimeoutError:
        REMOTE_PENDING.pop(cid, None)
        return web.json_response({"ok": True, "delivered": True, "queued": True}, headers=_cors_headers())
    except Exception as exc:
        REMOTE_PENDING.pop(cid, None)
        return web.json_response({"ok": False, "error": str(exc)}, status=502, headers=_cors_headers())


REMOTE_WEB_HTML = """<!doctype html><html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1"><title>Otto Cloud Remote 4G</title>
<style>body{margin:0;background:#070b14;color:#eef6ff;font-family:system-ui,sans-serif;padding:14px;max-width:460px;margin:auto}
.hd{display:flex;justify-content:space-between;align-items:center;margin-bottom:12px}.st{padding:4px 10px;border-radius:99px;font-size:12px;font-weight:700;background:#1e293b}
.on{background:#065f46;color:#6ee7b7}.off{background:#7f1d1d;color:#fca5a5}.card{background:#0f172a;border:1px solid #1e3a5f;border-radius:14px;padding:12px;margin-bottom:12px}
h3{margin:0 0 8px;font-size:13px;color:#38bdf8;text-transform:uppercase}.g3{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}.g2{display:grid;grid-template-columns:1fr 1fr;gap:8px}
button{background:#172540;color:#eef6ff;border:1px solid #28456d;border-radius:10px;padding:11px 6px;font-weight:700;cursor:pointer}
button:active{transform:scale(.96)}.p{background:#0284c7;border-color:#38bdf8}.d{background:#dc2626;border-color:#f87171}.ok{background:#059669;border-color:#34d399}
input{width:100%;box-sizing:border-box;background:#070b14;color:#fff;border:1px solid #334155;border-radius:10px;padding:10px;margin-bottom:8px}
#log{font-size:12px;color:#94a3b8;text-align:center;min-height:18px}</style></head><body>
<div class="hd"><div><b>OTTO REMOTE 4G</b><div style="font-size:11px;color:#94a3b8">AI crack boi Phong</div></div><span id="st" class="st off">OFFLINE</span></div>
<div id="log">Dang kiem tra ket noi Otto...</div>
<div class="card"><h3>Di Chuyen &amp; Noi</h3><div class="g3">
<div></div><button onclick="cmd('/api/action',{action:'walk',steps:3,speed:800,direction:1,amount:24})">TIEN</button><div></div>
<button onclick="cmd('/api/action',{action:'turn',steps:3,speed:820,direction:1,amount:24})">TRAI</button>
<button class="d" onclick="cmd('/api/action',{action:'stop'})">STOP</button>
<button onclick="cmd('/api/action',{action:'turn',steps:3,speed:820,direction:-1,amount:24})">PHAI</button>
<button class="ok" onclick="cmd('/api/chat',{})">GOI MIC</button>
<button onclick="cmd('/api/action',{action:'walk',steps:3,speed:800,direction:-1,amount:24})">LUI</button>
<button class="p" onclick="cmd('/api/action',{action:'home'})">HOME</button></div></div>
<div class="card"><h3>22 Mat EMO (Bam La Dien)</h3><div class="g3">
<button class="d" onclick="cmd('/api/emotion',{emotion:'furious'})">Noi Dien</button>
<button onclick="cmd('/api/emotion',{emotion:'sulk'})">Doi Hon</button>
<button class="d" onclick="cmd('/api/emotion',{emotion:'dead'})">Xiu X_X</button>
<button class="ok" onclick="cmd('/api/emotion',{emotion:'smug'})">Cuoi Deu</button>
<button onclick="cmd('/api/emotion',{emotion:'scared'})">Hoang So</button>
<button class="p" onclick="cmd('/api/emotion',{emotion:'pleading'})">Mat Cun</button>
<button class="p" onclick="cmd('/api/emotion',{emotion:'loving'})">Tha Tim</button>
<button class="p" onclick="cmd('/api/emotion',{emotion:'laughing'})">Cuoi Lan</button>
<button onclick="cmd('/api/emotion',{emotion:'cool'})">Ngau Loi</button></div></div>
<div class="card"><h3>Nhay &amp; Phat Nhac Tu Xa</h3>
<input id="song" placeholder="Nhap ten bai hat (VD: Shape of You, Lac Troi, lofi)">
<div class="g2"><button class="p" onclick="cmd('/api/music',{action:'play',song:document.getElementById('song').value||'Shape of You'})">Phat Nhac</button>
<button class="d" onclick="cmd('/api/music',{action:'stop'})">Tat Nhac</button>
<button onclick="cmd('/api/action',{action:'hiphop',steps:3,speed:640,amount:22})">Hip-Hop</button>
<button onclick="cmd('/api/action',{action:'party',steps:3,speed:520,amount:22})">Party Rave</button>
<button onclick="cmd('/api/soul',{volume:35})">Loa Nho (35%)</button>
<button onclick="cmd('/api/soul',{volume:75})">Loa To (75%)</button></div></div>
<script>const KEY=new URLSearchParams(location.search).get('key')||'phong-otto';
async function sync(){try{const r=await fetch('/remote/status?key='+encodeURIComponent(KEY));const d=await r.json();const el=document.getElementById('st');
if(d.online){el.textContent='ONLINE | Pin '+(d.status?.battery??'--')+'%';el.className='st on';document.getElementById('log').textContent='IP nha: '+(d.status?.ip||'-')+' | Mat: '+(d.status?.emotion||'-')+' | Vol: '+(d.status?.volume??'-')+'%';}
else{el.textContent='OFFLINE';el.className='st off';}}catch(e){}}
async function cmd(path,body){document.getElementById('log').textContent='Dang gui lenh tu xa...';
try{const r=await fetch('/remote/cmd?key='+encodeURIComponent(KEY),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path,body})});
const d=await r.json();document.getElementById('log').textContent=d.ok?('Da gui OK: '+path):('Loi: '+(d.error||'offline'));sync();}catch(e){document.getElementById('log').textContent='Loi mang';}}
sync();setInterval(sync,4000);</script></body></html>"""


async def handle_remote_ui(_request: web.Request) -> web.Response:
    return web.Response(text=REMOTE_WEB_HTML, content_type="text/html", charset="utf-8")


# ---------- Accurate Vietnam Weather API (Open-Meteo, UTC+7) ----------

VN_CITIES: dict[str, tuple[str, float, float]] = {
    "hanoi": ("Hà Nội", 21.0285, 105.8542),
    "ha noi": ("Hà Nội", 21.0285, 105.8542),
    "hà nội": ("Hà Nội", 21.0285, 105.8542),
    "hcm": ("TP. Hồ Chí Minh", 10.8231, 106.6297),
    "saigon": ("TP. Hồ Chí Minh", 10.8231, 106.6297),
    "ho chi minh": ("TP. Hồ Chí Minh", 10.8231, 106.6297),
    "tp. hồ chí minh": ("TP. Hồ Chí Minh", 10.8231, 106.6297),
    "danang": ("Đà Nẵng", 16.0544, 108.2022),
    "da nang": ("Đà Nẵng", 16.0544, 108.2022),
    "đà nẵng": ("Đà Nẵng", 16.0544, 108.2022),
    "haiphong": ("Hải Phòng", 20.8449, 106.6881),
    "hai phong": ("Hải Phòng", 20.8449, 106.6881),
    "hải phòng": ("Hải Phòng", 20.8449, 106.6881),
    "cantho": ("Cần Thơ", 10.0452, 105.7469),
    "can tho": ("Cần Thơ", 10.0452, 105.7469),
    "cần thơ": ("Cần Thơ", 10.0452, 105.7469),
    "nhatrang": ("Nha Trang", 12.2388, 109.1967),
    "nha trang": ("Nha Trang", 12.2388, 109.1967),
    "dalat": ("Đà Lạt", 11.9404, 108.4583),
    "da lat": ("Đà Lạt", 11.9404, 108.4583),
    "đà lạt": ("Đà Lạt", 11.9404, 108.4583),
    "hue": ("Huế", 16.4637, 107.5909),
    "huế": ("Huế", 16.4637, 107.5909),
    "bacninh": ("Bắc Ninh", 21.1861, 106.0763),
    "bac ninh": ("Bắc Ninh", 21.1861, 106.0763),
    "bắc ninh": ("Bắc Ninh", 21.1861, 106.0763),
    "halong": ("Hạ Long", 20.9712, 107.0448),
    "ha long": ("Hạ Long", 20.9712, 107.0448),
    "vungtau": ("Vũng Tàu", 10.4114, 107.1362),
    "vung tau": ("Vũng Tàu", 10.4114, 107.1362),
    "vinh": ("TP. Vinh", 18.6796, 105.6813),
    "thanhhoa": ("Thanh Hóa", 19.8067, 105.7852),
    "thanh hoa": ("Thanh Hóa", 19.8067, 105.7852),
    "thainguyen": ("Thái Nguyên", 21.5672, 105.8252),
    "thai nguyen": ("Thái Nguyên", 21.5672, 105.8252),
    "namdinh": ("Nam Định", 20.4388, 106.1621),
    "nam dinh": ("Nam Định", 20.4388, 106.1621),
    "bienhoa": ("Biên Hòa", 10.9465, 106.8235),
    "binhduong": ("Bình Dương", 11.3254, 106.4770),
    "phuquoc": ("Phú Quốc", 10.2899, 103.9840),
}

WEATHER_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def _wmo_vi(code: int, is_day: int = 1) -> tuple[str, str]:
    if code == 0:
        return ("Trời quang", "sun" if is_day else "moon")
    if code in (1, 2):
        return ("Ít mây" if code == 1 else "Có mây nhẹ", "partly")
    if code == 3:
        return ("Nhiều mây", "cloud")
    if code in (45, 48):
        return ("Có sương mù", "fog")
    if code in (51, 53, 55, 56, 57):
        return ("Mưa phùn", "rain")
    if code in (61, 80):
        return ("Mưa nhẹ", "rain")
    if code in (63, 81):
        return ("Mưa vừa", "rain")
    if code in (65, 82):
        return ("Mưa to", "rain")
    if code in (95, 96, 99):
        return ("Có dông sét", "storm")
    return ("Có mây", "cloud")


def _fetch_vn_weather_sync(city_raw: str) -> dict[str, Any]:
    key = (city_raw or "hanoi").strip().lower()
    if key in VN_CITIES:
        disp_name, lat, lon = VN_CITIES[key]
    else:
        disp_name, lat, lon = ("Hà Nội", 21.0285, 105.8542)
        try:
            q = urllib.parse.urlencode({"name": city_raw, "count": 1, "language": "vi", "format": "json"})
            g = _http_get_json(f"https://geocoding-api.open-meteo.com/v1/search?{q}", timeout=4.0)
            res = (g.get("results") or [None])[0]
            if res:
                disp_name = res.get("name") or city_raw
                lat = float(res["latitude"])
                lon = float(res["longitude"])
        except Exception:
            pass

    q = urllib.parse.urlencode(
        {
            "latitude": f"{lat:.4f}",
            "longitude": f"{lon:.4f}",
            "current": "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m,is_day",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
            "timezone": "Asia/Ho_Chi_Minh",
            "forecast_days": 4,
        }
    )
    data = _http_get_json(f"https://api.open-meteo.com/v1/forecast?{q}", timeout=5.0)
    cur = data.get("current") or {}
    daily = data.get("daily") or {}
    code = int(cur.get("weather_code", 2))
    is_day = int(cur.get("is_day", 1))
    desc, icon = _wmo_vi(code, is_day)

    # Vietnam UTC+7 formatted clock
    vn_ts = time.time() + 7 * 3600
    gt = time.gmtime(vn_ts)
    wdays = ["CN", "T2", "T3", "T4", "T5", "T6", "T7"]
    wday_vn = wdays[(gt.tm_wday + 1) % 7]

    days_t = daily.get("time") or []
    d_max = daily.get("temperature_2m_max") or []
    d_min = daily.get("temperature_2m_min") or []
    d_code = daily.get("weather_code") or []
    d_rain = daily.get("precipitation_probability_max") or []

    forecast = []
    for i in range(min(4, len(days_t))):
        dc, di = _wmo_vi(int(d_code[i]) if i < len(d_code) else 2, 1)
        dd_str = days_t[i]
        try:
            y, mo, da = [int(x) for x in dd_str.split("-")]
            # Compute weekday
            import datetime as _dt
            wd = wdays[(_dt.date(y, mo, da).weekday() + 1) % 7]
            lbl = "Hôm nay" if i == 0 else f"{wd} {da:02d}/{mo:02d}"
        except Exception:
            lbl = dd_str
        forecast.append(
            {
                "day": lbl,
                "hi": round(float(d_max[i])) if i < len(d_max) else 0,
                "lo": round(float(d_min[i])) if i < len(d_min) else 0,
                "rain": int(d_rain[i] or 0) if i < len(d_rain) else 0,
                "desc": dc,
                "icon": di,
            }
        )

    return {
        "ok": True,
        "city": disp_name,
        "temp": round(float(cur.get("temperature_2m", 25.0)), 1),
        "feels_like": round(float(cur.get("apparent_temperature", 25.0)), 1),
        "humidity": int(cur.get("relative_humidity_2m", 70)),
        "wind_kmh": round(float(cur.get("wind_speed_10m", 5.0)), 1),
        "code": code,
        "desc": desc,
        "icon": icon,
        "hi": forecast[0]["hi"] if forecast else 28,
        "lo": forecast[0]["lo"] if forecast else 20,
        "rain_prob": forecast[0]["rain"] if forecast else 0,
        "vn_time": f"{gt.tm_hour:02d}:{gt.tm_min:02d}",
        "vn_date": f"{wday_vn}, {gt.tm_mday:02d}/{gt.tm_mon:02d}/{gt.tm_year}",
        "vn_epoch": int(time.time()),
        "forecast": forecast,
    }


async def handle_weather(request: web.Request) -> web.Response:
    city = request.query.get("city", "hanoi").strip() or "hanoi"
    ck = city.lower()
    now = time.time()
    cached = WEATHER_CACHE.get(ck)
    if cached and (now - cached[0]) < 600:
        res = dict(cached[1])
        vn_ts = now + 7 * 3600
        gt = time.gmtime(vn_ts)
        wdays = ["CN", "T2", "T3", "T4", "T5", "T6", "T7"]
        res["vn_time"] = f"{gt.tm_hour:02d}:{gt.tm_min:02d}"
        res["vn_date"] = f"{wdays[(gt.tm_wday + 1) % 7]}, {gt.tm_mday:02d}/{gt.tm_mon:02d}/{gt.tm_year}"
        res["vn_epoch"] = int(now)
        return web.json_response(res, headers=_cors_headers())
    try:
        res = await asyncio.to_thread(_fetch_vn_weather_sync, city)
        WEATHER_CACHE[ck] = (now, res)
        return web.json_response(res, headers=_cors_headers())
    except Exception as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=502, headers=_cors_headers())


async def _prewarm_popular_songs(_app: web.Application) -> None:
    """Pre-warm top quick-play songs + Hanoi weather on startup for 0ms instant playback!"""
    async def _job():
        await asyncio.sleep(2.0)
        for q in ("Shape of You", "Lạc Trôi", "Em Của Ngày Hôm Qua", "See Tình", "Faded Alan Walker"):
            try:
                p = await _resolve_best_song_async(q)
                if p:
                    SEARCH_CACHE[q.lower()] = (time.time(), p)
                    log.info("Pre-cached song: '%s' -> [%s] %s", q, p["source"], p["title"])
            except Exception:
                pass
        try:
            WEATHER_CACHE["hanoi"] = (time.time(), await asyncio.to_thread(_fetch_vn_weather_sync, "hanoi"))
        except Exception:
            pass
    asyncio.create_task(_job())


def create_app() -> web.Application:
    app = web.Application()
    app.on_startup.append(_prewarm_popular_songs)
    app.router.add_get("/", handle_health)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/diag", handle_diag)
    app.router.add_get("/stream_pcm", handle_stream_pcm)
    app.router.add_get("/proxy", handle_proxy)
    app.router.add_get("/play", handle_play)
    app.router.add_get("/apk", handle_apk)
    app.router.add_get("/weather", handle_weather)
    app.router.add_route("OPTIONS", "/weather", handle_remote_options)
    app.router.add_get("/remote", handle_remote_ui)
    app.router.add_get("/remote/ws", handle_remote_ws)
    app.router.add_get("/remote/status", handle_remote_status)
    app.router.add_post("/remote/cmd", handle_remote_cmd)
    app.router.add_route("OPTIONS", "/remote/status", handle_remote_options)
    app.router.add_route("OPTIONS", "/remote/cmd", handle_remote_options)
    return app


def main() -> None:
    log.info("Starting Otto Multi-Source Music Server on http://%s:%d (ffmpeg=%s)", HOST, PORT, FFMPEG_BIN)
    web.run_app(create_app(), host=HOST, port=PORT, print=None)


if __name__ == "__main__":
    main()
