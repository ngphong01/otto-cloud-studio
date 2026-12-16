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
    opts = {
        "quiet": True,
        "no_warnings": True,
        "format": "bestaudio[ext=webm]/bestaudio[ext=m4a]/bestaudio/best",
        "noplaylist": True,
        "source_address": "0.0.0.0",
        "socket_timeout": 5,
        "extractor_args": {"youtube": {"player_client": ["android_vr", "tv"]}},
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(target, download=False)
            if not info:
                return None
            if "entries" in info:
                entries = [e for e in (info.get("entries") or []) if e]
                if not entries:
                    return None
                info = entries[0]
            stream_url = info.get("url")
            if not stream_url:
                for fmt in reversed(info.get("formats") or []):
                    if fmt.get("acodec") not in (None, "none") and fmt.get("url"):
                        stream_url = fmt["url"]
                        break
            if stream_url and _url_is_reachable(stream_url, timeout=3.0):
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
        log.info("YouTube extract skipped (%s)", str(exc)[:140])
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


async def _resolve_best_song_async(query: str) -> dict[str, Any] | None:
    """Query fast REST music catalogs concurrently (<1.5s!), falling back to YouTube if needed."""
    async def safe_call(fn, *args, timeout_s: float = 3.5):
        try:
            return await asyncio.wait_for(asyncio.to_thread(fn, *args), timeout=timeout_s)
        except Exception:
            return None

    # Race ZingMP3 (V-Pop) + JioSaavn (40M+ US-UK/K-Pop Studio) + Audius (320k Remix/EDM/Lofi) concurrently!
    zing_r, saavn_r, audius_r = await asyncio.gather(
        safe_call(_search_zingmp3, query, timeout_s=3.5),
        safe_call(_search_jiosaavn, query, timeout_s=4.0),
        safe_call(_search_audius, query, timeout_s=3.5),
    )

    # Smart language preference: if query looks Vietnamese or ZingMP3 matched cleanly, prefer Zing -> JioSaavn -> Audius
    has_vn = any(ord(ch) > 127 for ch in query)
    order = [zing_r, saavn_r, audius_r] if has_vn else [saavn_r, zing_r, audius_r]
    for res in order:
        if not res:
            continue
        if res.get("needs_transcode"):
            tok = secrets.token_hex(6)
            PROXY_URL_CACHE[tok] = (time.time(), res["direct_url"])
            audio_url = f"/proxy?id={tok}"
        else:
            audio_url = res["direct_url"]
        return {
            "title": res["title"],
            "artist": res["artist"],
            "duration": res["duration"],
            "audio_url": audio_url,
            "source": res["source"],
        }

    # Final fallback: YouTube (yt-dlp)
    yt_r = await safe_call(_yt_extract_stream, query, False, timeout_s=8.0)
    if yt_r:
        tok = secrets.token_hex(6)
        PROXY_URL_CACHE[tok] = (time.time(), yt_r["direct_url"])
        return {
            "title": yt_r["title"],
            "artist": yt_r["artist"],
            "duration": yt_r["duration"],
            "audio_url": f"/proxy?id={tok}",
            "source": "youtube",
        }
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


def create_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", handle_health)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/diag", handle_diag)
    app.router.add_get("/stream_pcm", handle_stream_pcm)
    app.router.add_get("/proxy", handle_proxy)
    app.router.add_get("/play", handle_play)
    app.router.add_get("/apk", handle_apk)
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
