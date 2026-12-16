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
import secrets
import shutil
import time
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
PROXY_URL_CACHE: dict[str, tuple[float, str]] = {}
YT_URL_CACHE: dict[str, tuple[float, str]] = {}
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


def _url_is_reachable(url: str, timeout: float = 4.0) -> bool:
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0", "Range": "bytes=0-1023"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read(256)
            return r.status in (200, 206) and len(data) > 64
    except Exception:
        return False


# ---------- Source 1: Warm In-Process YouTube (yt-dlp) ----------

def _yt_extract_stream(query_or_vid: str, is_vid: bool = False) -> dict[str, Any] | None:
    target = f"https://www.youtube.com/watch?v={query_or_vid}" if is_vid else f"ytsearch1:{query_or_vid}"
    clients_to_try = [
        ["android_vr", "tv", "mweb"],
        ["ios", "android"],
    ]
    for clients in clients_to_try:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "format": "bestaudio[ext=webm]/bestaudio[ext=m4a]/bestaudio/best",
            "noplaylist": True,
            "source_address": "0.0.0.0",
            "socket_timeout": 8,
            "extractor_args": {"youtube": {"player_client": clients}},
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
                if not stream_url:
                    for fmt in reversed(info.get("formats") or []):
                        if fmt.get("acodec") not in (None, "none") and fmt.get("url"):
                            stream_url = fmt["url"]
                            break
                if stream_url and _url_is_reachable(stream_url, timeout=3.5):
                    vid = info.get("id", query_or_vid)
                    YT_URL_CACHE[vid] = (time.time(), stream_url)
                    return {
                        "id": vid,
                        "title": info.get("title") or query_or_vid,
                        "artist": info.get("uploader") or "YouTube",
                        "duration": int(info.get("duration") or 240),
                        "direct_url": stream_url,
                        "source": "youtube",
                    }
        except Exception as exc:
            log.info("YouTube client %s skipped (%s)", clients, str(exc)[:140])
    return None


# ---------- Source 2: JioSaavn Official Studio Global Catalog ----------

def _search_jiosaavn(query: str) -> dict[str, Any] | None:
    try:
        q = urllib.parse.quote(query)
        data = _http_get_json(
            f"https://jiosaavn-api-privatecvc2.vercel.app/search/songs?limit=4&query={q}",
            timeout=6.0,
        )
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
            if best_url and _url_is_reachable(best_url, timeout=4.0):
                return {
                    "title": s.get("name") or query,
                    "artist": s.get("primaryArtists") or "JioSaavn",
                    "duration": int(s.get("duration") or 210),
                    "direct_url": best_url,
                    "needs_transcode": True,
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
        sdata = _http_get_json(f"https://ac.zingmp3.vn/v1/web/ac-suggestions?query={q}", timeout=5.0)
        candidates = []
        for grp in sdata.get("data", {}).get("items", []):
            for it in grp.get("suggestions", []):
                if it.get("type") == 1 and it.get("id"):
                    candidates.append(it)
                    if len(candidates) >= 5:
                        break
        if not candidates:
            return None

        api_key = "88265e23d4284f25963e6eedac8fbfa3"
        secret = b"2aa2d1c561e809b267f3638c4a307aab"
        path = "/api/v2/song/get/streaming"
        ctime = str(int(time.time()))
        cookie = _get_zing_cookie()

        for cand in candidates:
            sid = cand["id"]
            param = f"ctime={ctime}id={sid}version=1.6.34"
            h256 = hashlib.sha256(param.encode()).hexdigest()
            sig = hmac.new(secret, (path + h256).encode(), hashlib.sha512).hexdigest()
            surl = f"https://zingmp3.vn{path}?id={sid}&ctime={ctime}&version=1.6.34&sig={sig}&apiKey={api_key}"
            hdrs = {"Cookie": cookie} if cookie else {}
            mdata = _http_get_json(surl, headers=hdrs, timeout=5.0)
            if mdata.get("err") == -201:
                _ZING_COOKIE = ""
                cookie = _get_zing_cookie()
                mdata = _http_get_json(surl, headers={"Cookie": cookie}, timeout=5.0)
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
                    "source": "zingmp3",
                }
    except Exception as exc:
        log.info("ZingMP3 skipped: %s", str(exc)[:120])
    return None


# ---------- Source 4: Audius Global 320kbps MP3 ----------

def _search_audius(query: str) -> dict[str, Any] | None:
    try:
        q = urllib.parse.urlencode({"query": query, "limit": 5, "app_name": "otto"})
        data = _http_get_json(f"https://api.audius.co/v1/tracks/search?{q}", timeout=6.0)
        best = None
        for tr in data.get("data", []):
            if not tr.get("id") or tr.get("is_streamable") is False:
                continue
            dur = int(tr.get("duration") or 0)
            if dur < 45 and best is not None:
                continue
            best = tr
            if dur >= 45:
                break
        if best:
            tid = best["id"]
            return {
                "title": best.get("title") or query,
                "artist": (best.get("user") or {}).get("name") or "Audius",
                "duration": int(best.get("duration") or 200),
                "direct_url": f"https://api.audius.co/v1/tracks/{tid}/stream?app_name=otto",
                "needs_transcode": False,
                "source": "audius",
            }
    except Exception as exc:
        log.info("Audius skipped: %s", str(exc)[:120])
    return None


def _resolve_best_song(query: str) -> dict[str, Any] | None:
    # 1. Try YouTube (full catalog, instant in-process yt-dlp)
    res = _yt_extract_stream(query, is_vid=False)
    if res:
        tok = secrets.token_hex(6)
        PROXY_URL_CACHE[tok] = (time.time(), res["direct_url"])
        return {
            "title": res["title"],
            "artist": res["artist"],
            "duration": res["duration"],
            "audio_url": f"/proxy?id={tok}",
            "source": "youtube",
        }

    # 2. Try ZingMP3 (Vietnamese V-Pop / K-Pop / US-UK direct MP3)
    res = _search_zingmp3(query)
    if res:
        return {
            "title": res["title"],
            "artist": res["artist"],
            "duration": res["duration"],
            "audio_url": res["direct_url"],
            "source": "zingmp3",
        }

    # 3. Try JioSaavn Official Studio (40M+ global US-UK, K-Pop, Pop tracks -> ffmpeg MP3)
    res = _search_jiosaavn(query)
    if res:
        tok = secrets.token_hex(6)
        PROXY_URL_CACHE[tok] = (time.time(), res["direct_url"])
        return {
            "title": res["title"],
            "artist": res["artist"],
            "duration": res["duration"],
            "audio_url": f"/proxy?id={tok}",
            "source": "jiosaavn",
        }

    # 4. Try Audius 320kbps MP3 (Remix, EDM, Lofi, Hip-Hop, Indie)
    res = _search_audius(query)
    if res:
        return {
            "title": res["title"],
            "artist": res["artist"],
            "duration": res["duration"],
            "audio_url": res["direct_url"],
            "source": "audius",
        }

    return None


# ---------- HTTP Handlers ----------

async def handle_health(_request: web.Request) -> web.Response:
    return web.json_response(
        {
            "ok": True,
            "service": "otto-music-cloud",
            "version": "2.1",
            "engines": ["youtube", "zingmp3", "jiosaavn", "audius"],
            "port": PORT,
            "ffmpeg": FFMPEG_BIN,
            "cached_songs": len(SEARCH_CACHE),
        }
    )


async def handle_diag(request: web.Request) -> web.Response:
    q = request.query.get("q", "Shape of You").strip()
    t0 = time.time()
    yt_r = await asyncio.to_thread(_yt_extract_stream, q, False)
    t1 = time.time()
    js_r = await asyncio.to_thread(_search_jiosaavn, q)
    t2 = time.time()
    zg_r = await asyncio.to_thread(_search_zingmp3, q)
    t3 = time.time()
    au_r = await asyncio.to_thread(_search_audius, q)
    t4 = time.time()
    return web.json_response(
        {
            "query": q,
            "youtube": {"ok": bool(yt_r), "sec": round(t1 - t0, 2), "title": yt_r["title"] if yt_r else None},
            "jiosaavn": {"ok": bool(js_r), "sec": round(t2 - t1, 2), "title": js_r["title"] if js_r else None},
            "zingmp3": {"ok": bool(zg_r), "sec": round(t3 - t2, 2), "title": zg_r["title"] if zg_r else None},
            "audius": {"ok": bool(au_r), "sec": round(t4 - t3, 2), "title": au_r["title"] if au_r else None},
        }
    )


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
    payload = await asyncio.to_thread(_resolve_best_song, query)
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


async def _stream_ffmpeg_mp3(request: web.Request, media_url: str, label: str) -> web.StreamResponse:
    ffmpeg_cmd = [
        FFMPEG_BIN,
        "-hide_banner",
        "-loglevel",
        "error",
        "-user_agent",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        "-reconnect",
        "1",
        "-reconnect_streamed",
        "1",
        "-reconnect_delay_max",
        "3",
        "-i",
        media_url,
        "-vn",
        "-acodec",
        "libmp3lame",
        "-b:a",
        "128k",
        "-ar",
        "44100",
        "-ac",
        "1",
        "-f",
        "mp3",
        "pipe:1",
    ]
    log.info("Transcoding MP3 stream [%s]", label)
    proc = await asyncio.create_subprocess_exec(
        *ffmpeg_cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    resp = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "audio/mpeg",
            "Cache-Control": "no-cache",
            "X-Audio-Source": "Otto-Cloud-MP3-128k",
        },
    )
    await resp.prepare(request)

    total_sent = 0
    try:
        assert proc.stdout is not None
        while True:
            chunk = await proc.stdout.read(8192)
            if not chunk:
                break
            await resp.write(chunk)
            total_sent += len(chunk)
        await resp.write_eof()
    except (ConnectionResetError, asyncio.CancelledError, web.HTTPException):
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
    entry = PROXY_URL_CACHE.get(tok)
    if not entry or (time.time() - entry[0]) > URL_TTL_SEC:
        return web.Response(status=404, text="stream expired")
    return await _stream_ffmpeg_mp3(request, entry[1], f"proxy:{tok}")


async def handle_play(request: web.Request) -> web.StreamResponse:
    vid = request.query.get("v", "").strip()
    if not vid or len(vid) > 32:
        return web.Response(status=400, text="invalid video id")
    cached = YT_URL_CACHE.get(vid)
    media_url = cached[1] if (cached and (time.time() - cached[0]) < URL_TTL_SEC) else None
    if not media_url:
        res = await asyncio.to_thread(_yt_extract_stream, vid, True)
        media_url = res["direct_url"] if res else None
    if not media_url:
        return web.Response(status=502, text="youtube stream unavailable")
    return await _stream_ffmpeg_mp3(request, media_url, f"yt:{vid}")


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


def create_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", handle_health)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/diag", handle_diag)
    app.router.add_get("/stream_pcm", handle_stream_pcm)
    app.router.add_get("/proxy", handle_proxy)
    app.router.add_get("/play", handle_play)
    app.router.add_get("/apk", handle_apk)
    return app


def main() -> None:
    log.info("Starting Otto Multi-Source Music Server on http://%s:%d (ffmpeg=%s)", HOST, PORT, FFMPEG_BIN)
    web.run_app(create_app(), host=HOST, port=PORT, print=None)


if __name__ == "__main__":
    main()
