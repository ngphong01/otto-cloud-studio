"""Otto YouTube Music Bridge Server (Port 5005).

Provides a fast Xiaozhi-compatible HTTP music API backed by YouTube (`yt-dlp` + `ffmpeg`).
- GET /health
- GET /stream_pcm?song=<query>&artist=<artist>
    -> {"title": ..., "artist": ..., "audio_url": "/play?v=<id>", "duration": <sec>}
- GET /play?v=<video_id>
    -> Streaming 44100 Hz 128 kbps MP3 audio directly to ESP32 AudioStreamPlayer.

When this server is stopped, Otto firmware automatically falls back to built-in ZingMP3 Direct.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from typing import Any
from urllib.parse import quote

from aiohttp import web

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [YouTubeMusic] %(levelname)s %(message)s",
)
log = logging.getLogger("otto_youtube")

HOST = os.environ.get("OTTO_MUSIC_HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", os.environ.get("OTTO_MUSIC_PORT", "5005")))

SEARCH_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
STREAM_URL_CACHE: dict[str, tuple[float, str]] = {}
SEARCH_TTL_SEC = 600
STREAM_TTL_SEC = 1800


def find_ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    candidates = [
        r"C:\Users\ls\AppData\Local\Programs\Python\Python312\Scripts\ffmpeg.exe",
        r"C:\ffmpeg\bin\ffmpeg.exe",
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return "ffmpeg"


FFMPEG_BIN = find_ffmpeg()


def _run_ytdlp_search(query: str) -> dict[str, Any] | None:
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--force-ipv4",
        "--no-warnings",
        "--flat-playlist",
        "--print",
        "%(id)s|||%(title)s|||%(uploader)s|||%(duration)s",
        f"ytsearch1:{query}",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    if proc.returncode != 0:
        log.warning("yt-dlp search failed (%s): %s", proc.returncode, proc.stderr.strip()[:200])
        return None
    for line in proc.stdout.splitlines():
        line = line.strip()
        if "|||" not in line:
            continue
        parts = line.split("|||")
        if len(parts) < 4:
            continue
        vid, title, uploader, dur_raw = parts[0].strip(), parts[1].strip(), parts[2].strip(), parts[3].strip()
        if not vid:
            continue
        try:
            duration = int(float(dur_raw)) if dur_raw and dur_raw != "NA" else 240
        except ValueError:
            duration = 240
        return {
            "id": vid,
            "title": title or query,
            "artist": uploader if uploader and uploader != "NA" else "YouTube",
            "duration": duration,
        }
    return None


def _run_ytdlp_audio_url(video_id: str) -> str | None:
    now = time.time()
    cached = STREAM_URL_CACHE.get(video_id)
    if cached and (now - cached[0]) < STREAM_TTL_SEC:
        return cached[1]

    url = f"https://www.youtube.com/watch?v={video_id}"
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--force-ipv4",
        "--no-warnings",
        "-f",
        "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio",
        "-g",
        url,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    if proc.returncode != 0:
        log.warning("yt-dlp -g failed for %s: %s", video_id, proc.stderr.strip()[:200])
        return None
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line.startswith("http"):
            STREAM_URL_CACHE[video_id] = (time.time(), line)
            return line
    return None


async def handle_health(_request: web.Request) -> web.Response:
    return web.json_response(
        {
            "ok": True,
            "service": "otto-youtube-music",
            "port": PORT,
            "ffmpeg": FFMPEG_BIN,
            "cached_songs": len(SEARCH_CACHE),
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

    info = None
    cached = SEARCH_CACHE.get(cache_key)
    if cached and (now - cached[0]) < SEARCH_TTL_SEC:
        info = cached[1]
        log.info("Cache hit for '%s' -> %s (%s)", query, info["title"], info["id"])
    else:
        t0 = time.time()
        info = await asyncio.to_thread(_run_ytdlp_search, query)
        if not info:
            return web.json_response({"error": "song_not_found"}, status=404)
        SEARCH_CACHE[cache_key] = (now, info)
        log.info(
            "YouTube match in %.2fs: '%s' -> %s [%s] (%ds)",
            time.time() - t0,
            query,
            info["title"],
            info["id"],
            info["duration"],
        )

    payload = {
        "title": info["title"],
        "artist": info["artist"],
        "duration": info["duration"],
        "audio_url": f"/play?v={quote(info['id'])}",
        "source": "youtube",
    }
    return web.json_response(payload)


async def handle_play(request: web.Request) -> web.StreamResponse:
    video_id = request.query.get("v", "").strip()
    if not video_id or len(video_id) > 32:
        return web.Response(status=400, text="invalid video id")

    yt_url = f"https://www.youtube.com/watch?v={video_id}"
    yt_cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--force-ipv4",
        "--no-warnings",
        "--quiet",
        "--no-part",
        "--js-runtimes",
        "node",
        "--extractor-args",
        "youtube:player_client=tv,android_vr,mweb,web",
        "-f",
        "bestaudio[ext=webm]/bestaudio/best",
        "-o",
        "-",
        yt_url,
    ]
    ffmpeg_cmd = [
        FFMPEG_BIN,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        "pipe:0",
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

    log.info("Streaming YouTube MP3 via yt-dlp|ffmpeg for video=%s", video_id)
    yt_proc = await asyncio.create_subprocess_exec(
        *yt_cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    ff_proc = await asyncio.create_subprocess_exec(
        *ffmpeg_cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def pump_yt_to_ffmpeg() -> None:
        assert yt_proc.stdout is not None and ff_proc.stdin is not None
        try:
            while True:
                data = await yt_proc.stdout.read(16384)
                if not data:
                    break
                ff_proc.stdin.write(data)
                await ff_proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            try:
                ff_proc.stdin.close()
            except Exception:
                pass

    pump_task = asyncio.create_task(pump_yt_to_ffmpeg())

    resp = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "audio/mpeg",
            "Cache-Control": "no-cache",
            "X-Audio-Source": "YouTube-MP3-128k",
        },
    )
    await resp.prepare(request)

    total_sent = 0
    try:
        assert ff_proc.stdout is not None
        while True:
            chunk = await ff_proc.stdout.read(8192)
            if not chunk:
                break
            await resp.write(chunk)
            total_sent += len(chunk)
        await resp.write_eof()
    except (ConnectionResetError, asyncio.CancelledError, web.HTTPException):
        log.info("Client stopped stream video=%s after %d bytes", video_id, total_sent)
    finally:
        pump_task.cancel()
        for proc in (ff_proc, yt_proc):
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    proc.kill()
        if total_sent == 0 and ff_proc.stderr:
            err = (await ff_proc.stderr.read()).decode("utf-8", errors="ignore").strip()
            if err:
                log.warning("ffmpeg stderr: %s", err[:300])
        log.info("Finished stream video=%s (%d bytes)", video_id, total_sent)

    return resp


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
    app.router.add_get("/stream_pcm", handle_stream_pcm)
    app.router.add_get("/play", handle_play)
    app.router.add_get("/apk", handle_apk)
    return app


def main() -> None:
    log.info("Starting Otto YouTube Music Server on http://%s:%d (ffmpeg=%s)", HOST, PORT, FFMPEG_BIN)
    web.run_app(create_app(), host=HOST, port=PORT, print=None)


if __name__ == "__main__":
    main()
