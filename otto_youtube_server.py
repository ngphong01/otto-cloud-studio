from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import http.client
import importlib.util
import json
import logging
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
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


class _IPv4HTTPSConnection(http.client.HTTPSConnection):

    def connect(self) -> None:
        err: OSError | None = None
        for af, st, pr, _, sa in socket.getaddrinfo(self.host, self.port, socket.AF_INET, socket.SOCK_STREAM):
            s = socket.socket(af, st, pr)
            if self.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                s.settimeout(self.timeout)
            try:
                s.connect(sa)
                self.sock = self._context.wrap_socket(s, server_hostname=self.host)
                return
            except OSError as exc:
                err = exc
                s.close()
        if err is not None:
            raise err
        super().connect()


class _IPv4HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_IPv4HTTPSConnection, req, context=self._context)


_IPV4_OPENER = urllib.request.build_opener(_IPv4HTTPSHandler(context=ssl.create_default_context()))


def _url_is_reachable(
    url: str,
    timeout: float = 5.5,
    headers: dict[str, str] | None = None,
) -> bool:
    try:
        hdr = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Range": "bytes=0-65535"}
        if headers:
            hdr.update(headers)
            hdr["Range"] = "bytes=0-65535"
        req = urllib.request.Request(url, headers=hdr)
        open_fn = _IPV4_OPENER.open if "googlevideo.com" in url else urllib.request.urlopen
        with open_fn(req, timeout=timeout) as r:
            data = r.read(4096)
            return r.status in (200, 206) and len(data) > 512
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
    if hit_title == 0:
        score *= 0.35
    return round(min(1.0, score), 3)


def _yt_extract_stream(query_or_vid: str, is_vid: bool = False) -> dict[str, Any] | None:
    target = f"https://www.youtube.com/watch?v={query_or_vid}" if is_vid else f"ytsearch1:{query_or_vid}"
    clients_to_try = [["tv_embedded"]] if os.environ.get("RENDER") else [["tv_embedded"], ["tv_embedded"], ["android_vr"]]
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
                if stream_url and _url_is_reachable(stream_url, timeout=5.5, headers=hdrs):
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


def _search_soundcloud(query: str) -> dict[str, Any] | None:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "format": "http_mp3_1_0/bestaudio[protocol=https]/bestaudio/best",
        "noplaylist": True,
        "socket_timeout": 4,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"scsearch3:{query}", download=False)
            entries = [e for e in (info.get("entries") or []) if e and e.get("url")]
            best: dict[str, Any] | None = None
            best_score = -1.0
            for e in entries:
                dur = int(e.get("duration") or 0)
                eurl = str(e.get("url") or "")
                eurl_low = eurl.lower()
                if dur < 35 or "/preview/" in eurl_low or "preview_mp3" in eurl_low:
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
                        "direct_url": eurl,
                        "http_headers": dict(e.get("http_headers") or {}),
                        "match_score": sc,
                        "source": "soundcloud",
                    }
            return best
    except Exception as exc:
        log.info("SoundCloud skipped: %s", str(exc)[:120])
    return None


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


def _yt_search_queries(title: str, author: str = "") -> list[str]:
    full_q = _clean_yt_title_for_search(title, author)
    au_norm = _strip_accents_lower(re.sub(r"\s*-\s*Topic$|\s*Official$", "", author or "", flags=re.IGNORECASE))
    combo_low = f"{title} {author}".lower()
    style_hint = ""
    for kw in ("remix", "lofi", "lo-fi", "piano", "acoustic", "cover", "nonstop", "edm"):
        if kw in combo_low:
            style_hint = kw
            break

    raw_parts = re.split(r"[,|–—/•]+|\s+-\s+", title or "")
    seg_queries: list[str] = []
    for part in raw_parts:
        seg = _clean_yt_title_for_search(part, "")
        seg_norm = _strip_accents_lower(seg)
        words = seg.split()
        if len(words) < 2 or len(seg_norm) < 4:
            continue
        if au_norm and (seg_norm == au_norm or seg_norm in au_norm):
            continue
        if len(words) > 7:
            seg = " ".join(words[:7])
        if style_hint and style_hint not in seg.lower():
            seg = f"{seg} {style_hint}"
        seg_queries.append(seg)

    ordered: list[str] = []
    if len(full_q.split()) <= 10:
        ordered.append(full_q)
        ordered.extend(seg_queries[:2])
    else:
        ordered.extend(seg_queries[:2])
        ordered.append(" ".join(full_q.split()[:7]))
        ordered.append(full_q)

    deduped: list[str] = []
    seen: set[str] = set()
    for q in ordered:
        k = _strip_accents_lower(q)
        if k and k not in seen:
            seen.add(k)
            deduped.append(q)
    return deduped or [full_q]


async def _resolve_best_song_async(query: str, min_score: float = 0.0) -> dict[str, Any] | None:
    def _wrap(res: dict[str, Any], override_title: str = "") -> dict[str, Any]:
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

    yt_vid = _extract_youtube_id(query)
    if yt_vid:
        log.info("Detected YouTube link video_id=%s", yt_vid)
        yt_task = asyncio.create_task(asyncio.to_thread(_yt_extract_stream, yt_vid, True))
        oe_task = asyncio.create_task(asyncio.to_thread(_fetch_yt_oembed, yt_vid))
        try:
            yt_r = await asyncio.wait_for(yt_task, timeout=2.0 if os.environ.get("RENDER") else 6.0)
        except Exception:
            yt_r = None
        if yt_r and yt_r.get("direct_url"):
            oe_task.cancel()
            log.info("YouTube DIRECT exact audio extracted for %s -> %s", yt_vid, yt_r.get("title"))
            return _wrap(yt_r)

        try:
            oe = await asyncio.wait_for(oe_task, timeout=2.5)
        except Exception:
            oe = None
        if oe:
            yt_title, yt_author = oe
            candidates = _yt_search_queries(yt_title, yt_author)
            for idx, cand_q in enumerate(candidates[:2]):
                req_score = 0.42 if idx == 0 else 0.36
                log.info("YouTube oEmbed '%s' -> match try #%d: '%s'", yt_title, idx + 1, cand_q)
                matched = await _resolve_best_song_async(cand_q, min_score=req_score)
                if matched:
                    if matched.get("match_score", 0.0) >= 0.58 and idx == 0 and len(yt_title) <= 68:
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
        asyncio.create_task(run_engine(_search_soundcloud, "soundcloud", 5.2)),
        asyncio.create_task(run_engine(_search_jiosaavn, "jiosaavn", 3.0)),
        asyncio.create_task(run_engine(_search_audius, "audius", 3.0)),
    }

    best_res: dict[str, Any] | None = None
    best_score = -1.0
    pending = set(tasks)
    deadline = time.time() + (5.2 if min_score > 0 else 3.8)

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
            eff = sc + (0.06 if (has_vn and name in ("zingmp3", "soundcloud")) else 0.0)
            if eff > best_score:
                best_score = eff
                best_res = res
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


async def handle_health(_request: web.Request) -> web.Response:
    brain_key_ok = False
    if EMBEDDED_BRAIN is not None:
        try:
            k = str(EMBEDDED_BRAIN.load_config().get("gemini_api_key", "")).strip()
            brain_key_ok = bool(k) and "FakeKey" not in k
        except Exception:
            brain_key_ok = False
    return web.json_response(
        {
            "ok": True,
            "service": "otto-music-cloud",
            "version": "3.3",
            "engines": ["jiosaavn", "zingmp3", "audius", "youtube"],
            "port": PORT,
            "ffmpeg": FFMPEG_BIN,
            "cached_songs": len(SEARCH_CACHE),
            "embedded_brain": EMBEDDED_BRAIN is not None,
            "brain_key_configured": brain_key_ok,
            "walkie_clips": len(WALKIE_CLIPS),
        },
        headers=_cors_headers(),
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
    max_cache_bytes: int = 8 * 1024 * 1024,
) -> str | None:
    now = time.time()
    cached = LOCAL_MEDIA_CACHE.get(cache_key)
    if cached and (now - cached[0]) < URL_TTL_SEC and os.path.isfile(cached[1]) and os.path.getsize(cached[1]) > 4096:
        return cached[1]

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
                with _IPV4_OPENER.open(req, timeout=8) as r:
                    cr = r.headers.get("Content-Range", "")
                    if "/" in cr:
                        try:
                            total_len = int(cr.rsplit("/", 1)[1])
                        except ValueError:
                            pass
                    if total_len is not None and total_len > max_cache_bytes:
                        log.info(
                            "YouTube stream [%s] is %.1f MB (>8MB) -> switching to live IPv4 Range pipe",
                            cache_key,
                            total_len / (1024 * 1024),
                        )
                        raise RuntimeError("use_live_pipe")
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
                    if offset >= max_cache_bytes:
                        raise RuntimeError("use_live_pipe")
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
        if "use_live_pipe" not in str(exc):
            log.warning("YouTube Range cache failed [%s]: %s", cache_key, str(exc)[:140])
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
    return None


def _fetch_googlevideo_range(
    media_url: str,
    offset: int,
    span: int,
    extra_headers: dict[str, str] | None = None,
) -> tuple[bytes, int | None, int]:
    hdr = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    if extra_headers:
        hdr.update(extra_headers)
    hdr["Range"] = f"bytes={offset}-{offset + span - 1}"
    req = urllib.request.Request(media_url, headers=hdr)
    with _IPV4_OPENER.open(req, timeout=10) as r:
        total_len = None
        cr = r.headers.get("Content-Range", "")
        if "/" in cr:
            try:
                total_len = int(cr.rsplit("/", 1)[1])
            except ValueError:
                pass
        data = r.read()
        return data, total_len, int(getattr(r, "status", 200))


async def _feed_googlevideo_to_stdin(
    media_url: str,
    extra_headers: dict[str, str] | None,
    stdin: asyncio.StreamWriter,
    label: str,
) -> None:
    offset = 0
    total_len: int | None = None
    span = 512 * 1024
    try:
        while True:
            cur_span = span
            if total_len is not None:
                rem = total_len - offset
                if rem <= 0:
                    break
                cur_span = min(span, rem)
            data, tlen, status = await asyncio.to_thread(
                _fetch_googlevideo_range, media_url, offset, cur_span, extra_headers
            )
            if tlen is not None:
                total_len = tlen
            if not data:
                break
            stdin.write(data)
            await stdin.drain()
            offset += len(data)
            if status == 200 or (total_len is not None and offset >= total_len):
                break
    except (BrokenPipeError, ConnectionResetError, asyncio.CancelledError):
        pass
    except Exception as exc:
        log.warning("YouTube live pipe stopped [%s] at %dB: %s", label, offset, str(exc)[:120])
    finally:
        try:
            stdin.close()
        except Exception:
            pass


class RawStreamResponse(web.StreamResponse):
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
    use_yt_pipe = False
    if "googlevideo.com" in media_url:
        local_p = await asyncio.to_thread(_download_googlevideo_cached, label, media_url, extra_headers)
        if local_p:
            input_src = local_p
            is_local_file = True
        else:
            input_src = "pipe:0"
            use_yt_pipe = True

    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
    hdr_lines: list[str] = []
    if extra_headers and not is_local_file and not use_yt_pipe:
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
    if not is_local_file and not use_yt_pipe:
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
    if start_sec > 0 and not use_yt_pipe:
        ffmpeg_cmd += ["-ss", str(start_sec)]
    ffmpeg_cmd += [
        "-i",
        input_src,
    ]
    if start_sec > 0 and use_yt_pipe:
        ffmpeg_cmd += ["-ss", str(start_sec)]
    ffmpeg_cmd += [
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
    log.info("Studio EQ MP3 stream [%s] ss=%ds pipe=%s", label, start_sec, use_yt_pipe)
    proc = await asyncio.create_subprocess_exec(
        *ffmpeg_cmd,
        stdin=asyncio.subprocess.PIPE if use_yt_pipe else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    feeder_task: asyncio.Task[None] | None = None
    if use_yt_pipe and proc.stdin is not None:
        feeder_task = asyncio.create_task(
            _feed_googlevideo_to_stdin(media_url, extra_headers, proc.stdin, label)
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
    burst_bytes = 96 * 1024
    pace_bps = 18 * 1024
    pace_t0 = 0.0
    try:
        assert proc.stdout is not None
        while True:
            chunk = await proc.stdout.read(8192)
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
        if feeder_task is not None and not feeder_task.done():
            feeder_task.cancel()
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
    apk_path = os.environ.get("OTTO_APK_PATH", "").strip()
    if not apk_path or not os.path.isfile(apk_path):
        local_same_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "OttoStudio.apk")
        apk_path = local_same_dir if os.path.isfile(local_same_dir) else os.path.join(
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
        "Access-Control-Allow-Headers": "Content-Type, X-Remote-Key, X-Client-Id",
    }


REMOTE_KEY = os.environ.get("OTTO_REMOTE_KEY", "phong-otto").strip() or "phong-otto"
LOCK_ADMIN_PIN = os.environ.get("OTTO_ADMIN_PIN", "1234").strip() or "1234"
LOCK_TTL_SEC = 45.0
REMOTE_ROBOTS: dict[str, dict[str, Any]] = {}
REMOTE_PENDING: dict[str, asyncio.Future] = {}
REMOTE_CMD_SEQ = 0
REMOTE_BRAINS: dict[str, dict[str, Any]] = {}
BRAIN_PENDING: dict[str, asyncio.Future] = {}
BRAIN_CMD_SEQ = 0
PC_MUSIC_PINGS: dict[str, float] = {}
REMOTE_LOCKS: dict[str, dict[str, Any]] = {}
LAST_CHAT_CMD_TS: dict[str, float] = {}
LAST_CHAT_CMD_ACTION: dict[str, str] = {}
WALKIE_CLIPS: dict[str, tuple[float, bytes]] = {}
WALKIE_INBOX: dict[str, list[dict[str, Any]]] = {}
WALKIE_CLIP_TTL_SEC = 600.0
EMBEDDED_BRAIN: Any = None


def _public_base_url(request: web.Request) -> str:
    fwd = (request.headers.get("X-Forwarded-Proto") or "").lower().strip()
    is_https = (fwd == "https") or (request.scheme == "https") or bool(os.environ.get("RENDER"))
    scheme = "https" if is_https else "http"
    host = request.headers.get("Host") or f"127.0.0.1:{PORT}"
    return f"{scheme}://{host}"


def _transcode_to_walkie_mp3(raw_audio: bytes) -> bytes | None:
    if not raw_audio or len(raw_audio) < 64:
        return None
    flt = (
        "highpass=f=120,"
        "equalizer=f=2200:t=q:w=1.1:g=2.5,"
        "acompressor=threshold=-16dB:ratio=3.0:attack=5:release=100:makeup=2.2,"
        "alimiter=limit=0.92,"
        "apad=pad_dur=0.35"
    )
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(prefix="otto_wk_", suffix=".bin", delete=False) as tf:
            tf.write(raw_audio)
            tmp_path = tf.name
        proc = subprocess.run(
            [
                FFMPEG_BIN, "-hide_banner", "-loglevel", "error",
                "-i", tmp_path,
                "-vn", "-af", flt,
                "-ar", "44100", "-ac", "1", "-b:a", "128k",
                "-f", "mp3", "pipe:1",
            ],
            capture_output=True,
            timeout=15.0,
        )
        if proc.returncode == 0 and proc.stdout and len(proc.stdout) > 256:
            return proc.stdout
        log.warning("Walkie ffmpeg transcode failed rc=%d err=%s", proc.returncode, proc.stderr.decode("utf-8", "ignore")[:180])
    except Exception as exc:
        log.warning("Walkie ffmpeg error: %s", exc)
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return None


def _transcode_to_wav_8k(raw_audio: bytes) -> bytes | None:
    if not raw_audio or len(raw_audio) < 64:
        return None
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(prefix="otto_ai_", suffix=".bin", delete=False) as tf:
            tf.write(raw_audio)
            tmp_path = tf.name
        proc = subprocess.run(
            [
                FFMPEG_BIN, "-hide_banner", "-loglevel", "error",
                "-i", tmp_path,
                "-vn", "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le",
                "-f", "wav", "pipe:1",
            ],
            capture_output=True,
            timeout=15.0,
        )
        if proc.returncode == 0 and proc.stdout and len(proc.stdout) > 512:
            return proc.stdout
        log.warning("AI voice wav8k transcode failed rc=%d err=%s", proc.returncode, proc.stderr.decode("utf-8", "ignore")[:180])
    except Exception as exc:
        log.warning("AI voice wav8k error: %s", exc)
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return None


def _pcm24k_to_walkie_mp3(pcm_bytes: bytes) -> bytes | None:
    if not pcm_bytes or len(pcm_bytes) < 640:
        return None
    flt = (
        "highpass=f=110,"
        "equalizer=f=2400:t=q:w=1.1:g=2.2,"
        "acompressor=threshold=-16dB:ratio=2.8:attack=5:release=100:makeup=2.0,"
        "alimiter=limit=0.92,"
        "apad=pad_dur=0.35"
    )
    try:
        proc = subprocess.run(
            [
                FFMPEG_BIN, "-hide_banner", "-loglevel", "error",
                "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", "pipe:0",
                "-af", flt, "-ar", "44100", "-ac", "1", "-b:a", "128k",
                "-f", "mp3", "pipe:1",
            ],
            input=pcm_bytes,
            capture_output=True,
            timeout=15.0,
        )
        if proc.returncode == 0 and proc.stdout and len(proc.stdout) > 256:
            return proc.stdout
    except Exception as exc:
        log.warning("TTS PCM->MP3 error: %s", exc)
    return None


def _store_walkie_clip(mp3_bytes: bytes) -> str:
    now = time.time()
    for k in list(WALKIE_CLIPS.keys()):
        if (now - WALKIE_CLIPS[k][0]) > WALKIE_CLIP_TTL_SEC:
            WALKIE_CLIPS.pop(k, None)
    while len(WALKIE_CLIPS) >= 24:
        oldest = min(WALKIE_CLIPS, key=lambda k: WALKIE_CLIPS[k][0])
        WALKIE_CLIPS.pop(oldest, None)
    cid = secrets.token_hex(6)
    WALKIE_CLIPS[cid] = (now, mp3_bytes)
    return cid


async def _send_robot_ws_fire(key: str, path: str, body: dict[str, Any]) -> bool:
    global REMOTE_CMD_SEQ
    entry = REMOTE_ROBOTS.get(key)
    ws = entry.get("ws") if entry else None
    if ws is None or ws.closed:
        return False
    if path == "/api/chat":
        chat_act = str((body or {}).get("action", "toggle")).lower().strip() if isinstance(body, dict) else "toggle"
        cur_mic = _current_mic_state(key)
        now_ts = time.time()
        if chat_act == "open" and cur_mic in ("connecting", "listening", "thinking", "speaking"):
            return web.json_response(
                {"ok": True, "delivered": False, "already_open": True, "mic_state": cur_mic},
                headers=_cors_headers(),
            )
        if chat_act == "close" and cur_mic == "idle":
            return web.json_response(
                {"ok": True, "delivered": False, "already_closed": True, "mic_state": "idle"},
                headers=_cors_headers(),
            )
        if (now_ts - LAST_CHAT_CMD_TS.get(key, 0.0)) < 3.0:
            return web.json_response(
                {"ok": True, "delivered": False, "debounced": True, "mic_state": cur_mic},
                headers=_cors_headers(),
            )
        LAST_CHAT_CMD_TS[key] = now_ts
        LAST_CHAT_CMD_ACTION[key] = chat_act

    REMOTE_CMD_SEQ += 1
    cid = f"w{REMOTE_CMD_SEQ}"
    try:
        await ws.send_str(json.dumps({"type": "cmd", "id": cid, "path": path, "body": body}, ensure_ascii=False))
        return True
    except Exception as exc:
        log.warning("WS fire (%s) failed: %s", path, exc)
        return False


def _embedded_brain_ready() -> bool:
    if EMBEDDED_BRAIN is None:
        return False
    try:
        k = str(EMBEDDED_BRAIN.load_config().get("gemini_api_key", "")).strip()
        return bool(k) and "FakeKey" not in k
    except Exception:
        return False


def _init_embedded_brain() -> Any:
    global EMBEDDED_BRAIN
    if EMBEDDED_BRAIN is not None:
        return EMBEDDED_BRAIN
    embed_flag = os.environ.get("OTTO_EMBED_BRAIN", "").strip().lower()
    want_embed = embed_flag in ("1", "true", "yes") or bool(os.environ.get("RENDER")) or bool(os.environ.get("SPACE_ID"))
    if not want_embed or embed_flag in ("0", "false", "no"):
        return None
    brain_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "otto_brain_server.py")
    if not os.path.isfile(brain_file):
        return None
    try:
        spec = importlib.util.spec_from_file_location("otto_embedded_brain", brain_file)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules["otto_embedded_brain"] = mod
        spec.loader.exec_module(mod)
        mod.EMBEDDED_IN_CLOUD = True

        async def _cloud_dispatch(path: str, body: dict[str, Any]) -> None:
            await _send_robot_ws_fire(REMOTE_KEY, path, body)

        def _cloud_status() -> dict[str, Any] | None:
            e = REMOTE_ROBOTS.get(REMOTE_KEY)
            return dict(e.get("status", {})) if (e and isinstance(e.get("status"), dict)) else None

        async def _walkie_inbox_hook(wav_bytes: bytes, text: str, sender: str) -> bool:
            mp3 = await asyncio.to_thread(_transcode_to_walkie_mp3, wav_bytes)
            if not mp3:
                return False
            clip_id = _store_walkie_clip(mp3)
            box = WALKIE_INBOX.setdefault(REMOTE_KEY, [])
            box.insert(
                0,
                {
                    "id": clip_id,
                    "ts": int(time.time()),
                    "sender": sender or "Bé ở nhà",
                    "text": (text or "Lời nhắn thoại từ bé ở nhà")[:220],
                    "clip_path": f"/remote/walkie/clip/{clip_id}.mp3",
                    "bytes": len(mp3),
                },
            )
            del box[20:]
            log.info("Walkie inbox saved child voice clip=%s (%d B): %s", clip_id, len(mp3), text[:60])
            return True

        mod.CLOUD_DISPATCH_HOOK = _cloud_dispatch
        mod.CLOUD_STATUS_HOOK = _cloud_status
        mod.WALKIE_INBOX_HOOK = _walkie_inbox_hook
        EMBEDDED_BRAIN = mod
        log.info("Embedded Cloud Super-Brain loaded cleanly (audio_backend=%s)", "pyav" if mod.HAS_PYAV else "libopus-ctypes")
        return mod
    except Exception as exc:
        log.warning("Could not load embedded otto_brain_server.py: %s", exc)
        return None


def _current_mic_state(key: str) -> str:
    now = time.time()
    if EMBEDDED_BRAIN is not None:
        ms = getattr(EMBEDDED_BRAIN, "MIC_STATE", None)
        if isinstance(ms, dict):
            st = str(ms.get("state", "idle"))
            upd = float(ms.get("updated_at", 0.0))
            if st == "connecting" and (now - upd) > 12.0:
                st = "idle"
            if st != "idle":
                return st
    bentry = REMOTE_BRAINS.get(key)
    if bentry and bentry.get("ws") and not bentry["ws"].closed and (now - bentry.get("last_seen", 0)) < 90:
        bst = str(bentry.get("mic_state", "idle"))
        if bst != "idle":
            return bst
    if LAST_CHAT_CMD_ACTION.get(key) in ("open", "toggle") and (now - LAST_CHAT_CMD_TS.get(key, 0.0)) < 4.0:
        return "connecting"
    return "idle"


def _get_active_lock(key: str) -> dict[str, Any] | None:
    lk = REMOTE_LOCKS.get(key)
    if not lk:
        return None
    if time.time() >= float(lk.get("expires_at", 0.0)):
        REMOTE_LOCKS.pop(key, None)
        return None
    return lk


def _serialize_lock(key: str) -> dict[str, Any]:
    lk = _get_active_lock(key)
    if not lk:
        return {"locked": False, "holder_id": "", "holder_name": "", "ttl_sec": 0.0}
    return {
        "locked": True,
        "holder_id": lk["holder_id"],
        "holder_name": lk["holder_name"],
        "ttl_sec": round(max(0.0, lk["expires_at"] - time.time()), 1),
    }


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

    bentry = REMOTE_BRAINS.get(key)
    bws = bentry.get("ws") if bentry else None
    relay_brain_online = bool(bws is not None and not bws.closed and (now - bentry.get("last_seen", 0)) < 90)
    cloud_brain_online = _embedded_brain_ready()
    brain_online = cloud_brain_online or relay_brain_online
    brain_mode = "cloud" if cloud_brain_online else ("relay" if relay_brain_online else "offline")
    if EMBEDDED_BRAIN is not None and cloud_brain_online:
        bst = EMBEDDED_BRAIN._build_public_brain_status()
        brain_voice = str(bst.get("current", ""))
        brain_style = str(bst.get("voice_style", "natural"))
        bot_name = str(bst.get("bot_name", "Otto"))
        owner_name = str(bst.get("owner_name", "anh Phong"))
    elif relay_brain_online and bentry:
        brain_voice = str(bentry.get("current", ""))
        brain_style = str(bentry.get("voice_style", "natural"))
        bot_name = str(bentry.get("bot_name", "Otto"))
        owner_name = str(bentry.get("owner_name", "anh Phong"))
    else:
        brain_voice = ""
        brain_style = "natural"
        bot_name = "Otto"
        owner_name = "anh Phong"

    last_pc_ping = PC_MUSIC_PINGS.get(key, 0.0)
    pc_music_online = bool(last_pc_ping > 0 and (now - last_pc_ping) < 180.0)

    return web.json_response(
        {
            "ok": True,
            "online": online,
            "last_seen_sec": round(now - entry["last_seen"], 1) if entry else None,
            "brain_online": brain_online,
            "brain_mode": brain_mode,
            "brain_voice": brain_voice,
            "brain_style": brain_style,
            "bot_name": bot_name,
            "owner_name": owner_name,
            "pc_music_online": pc_music_online,
            "mic_state": _current_mic_state(key),
            "walkie_inbox_count": len(WALKIE_INBOX.get(key, [])),
            "lock": _serialize_lock(key),
            "status": entry.get("status", {}) if entry else {},
        },
        headers=_cors_headers(),
    )


async def handle_remote_lock_get(request: web.Request) -> web.Response:
    key = _check_remote_key(request)
    if not key:
        return web.json_response({"ok": False, "error": "invalid_key"}, status=403, headers=_cors_headers())
    return web.json_response({"ok": True, **_serialize_lock(key)}, headers=_cors_headers())


async def handle_remote_lock_post(request: web.Request) -> web.Response:
    key = _check_remote_key(request)
    if not key:
        return web.json_response({"ok": False, "error": "invalid_key"}, status=403, headers=_cors_headers())
    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad_json"}, status=400, headers=_cors_headers())

    action = str(payload.get("action", "claim")).lower().strip()
    client_id = str(payload.get("client_id") or request.headers.get("X-Client-Id") or "").strip()[:64]
    name = str(payload.get("name", "Thiết bị")).strip()[:36] or "Thiết bị"
    pin = str(payload.get("pin", "")).strip()
    now = time.time()
    lk = _get_active_lock(key)

    if action == "release":
        if lk and client_id and lk["holder_id"] == client_id:
            REMOTE_LOCKS.pop(key, None)
            log.info("Controller lock RELEASED by %s (%s)", name, client_id)
            return web.json_response({"ok": True, "released": True, **_serialize_lock(key)}, headers=_cors_headers())
        return web.json_response({"ok": True, "released": False, **_serialize_lock(key)}, headers=_cors_headers())

    if not client_id:
        return web.json_response({"ok": False, "error": "missing_client_id"}, status=400, headers=_cors_headers())

    if action == "takeover":
        if pin != LOCK_ADMIN_PIN:
            return web.json_response({"ok": False, "granted": False, "error": "wrong_pin", **_serialize_lock(key)}, status=403, headers=_cors_headers())
        REMOTE_LOCKS[key] = {"holder_id": client_id, "holder_name": name, "claimed_at": now, "expires_at": now + LOCK_TTL_SEC}
        log.info("Controller lock TAKEOVER by %s (%s)", name, client_id)
        return web.json_response({"ok": True, "granted": True, "takeover": True, **_serialize_lock(key)}, headers=_cors_headers())

    if action in ("claim", "heartbeat"):
        if lk is None or lk["holder_id"] == client_id:
            REMOTE_LOCKS[key] = {
                "holder_id": client_id,
                "holder_name": name,
                "claimed_at": lk["claimed_at"] if lk else now,
                "expires_at": now + LOCK_TTL_SEC,
            }
            if lk is None:
                log.info("Controller lock CLAIMED by %s (%s)", name, client_id)
            return web.json_response({"ok": True, "granted": True, **_serialize_lock(key)}, headers=_cors_headers())
        return web.json_response(
            {"ok": False, "granted": False, "error": "busy", **_serialize_lock(key)},
            headers=_cors_headers(),
        )

    return web.json_response({"ok": False, "error": "unknown_action"}, status=400, headers=_cors_headers())


async def handle_remote_pc_ping(request: web.Request) -> web.Response:
    key = _check_remote_key(request)
    if not key:
        return web.json_response({"ok": False, "error": "invalid_key"}, status=403, headers=_cors_headers())
    now = time.time()
    PC_MUSIC_PINGS[key] = now
    return web.json_response({"ok": True, "ts": int(now)}, headers=_cors_headers())


async def handle_remote_brain_ws(request: web.Request) -> web.WebSocketResponse:
    key = _check_remote_key(request)
    if not key:
        return web.Response(status=403, text="invalid remote key")

    ws = web.WebSocketResponse(heartbeat=25.0, max_msg_size=65536)
    await ws.prepare(request)

    prev = REMOTE_BRAINS.get(key)
    if prev and prev.get("ws") and not prev["ws"].closed:
        try:
            await prev["ws"].close()
        except Exception:
            pass

    now = time.time()
    entry: dict[str, Any] = {
        "ws": ws,
        "current": prev.get("current", "turbo") if prev else "turbo",
        "presets": prev.get("presets", []) if prev else [],
        "connected_at": now,
        "last_seen": now,
        "peer": request.remote or "",
    }
    REMOTE_BRAINS[key] = entry
    log.info("Remote Super-Brain CONNECTED (key=%s peer=%s)", key, entry["peer"])

    try:
        async for msg in ws:
            entry["last_seen"] = time.time()
            if msg.type == web.WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                except Exception:
                    continue
                mtype = data.get("type")
                if mtype == "brain_status":
                    if isinstance(data.get("current"), str):
                        entry["current"] = data["current"]
                    if isinstance(data.get("presets"), list):
                        entry["presets"] = data["presets"]
                    if isinstance(data.get("styles"), list):
                        entry["styles"] = data["styles"]
                    if isinstance(data.get("voice_style"), str):
                        entry["voice_style"] = data["voice_style"]
                    if isinstance(data.get("voice_style_custom"), str):
                        entry["voice_style_custom"] = data["voice_style_custom"]
                    if isinstance(data.get("bot_name"), str):
                        entry["bot_name"] = data["bot_name"]
                    if isinstance(data.get("owner_name"), str):
                        entry["owner_name"] = data["owner_name"]
                    if isinstance(data.get("external_tts"), dict):
                        entry["external_tts"] = data["external_tts"]
                    if isinstance(data.get("mic_state"), str):
                        entry["mic_state"] = data["mic_state"]
                elif mtype == "ack":
                    cid = str(data.get("id", ""))
                    fut = BRAIN_PENDING.pop(cid, None)
                    if fut and not fut.done():
                        fut.set_result(data)
            elif msg.type == web.WSMsgType.ERROR:
                log.warning("Remote Brain WS error: %s", ws.exception())
    finally:
        if REMOTE_BRAINS.get(key) is entry:
            entry["ws"] = None
        log.info("Remote Super-Brain DISCONNECTED (key=%s)", key)

    return ws


async def handle_remote_brain_voices(request: web.Request) -> web.Response:
    key = _check_remote_key(request)
    if not key:
        return web.json_response({"ok": False, "error": "invalid_key"}, status=403, headers=_cors_headers())
    if EMBEDDED_BRAIN is not None and _embedded_brain_ready():
        st = EMBEDDED_BRAIN._build_public_brain_status()
        return web.json_response(
            {
                "ok": True,
                "online": True,
                "mode": "cloud",
                "current": st["current"],
                "voice_style": st["voice_style"],
                "voice_style_custom": st["voice_style_custom"],
                "bot_name": st["bot_name"],
                "owner_name": st["owner_name"],
                "external_tts": st["external_tts"],
                "presets": st["presets"],
                "styles": st["styles"],
            },
            headers=_cors_headers(),
        )
    now = time.time()
    entry = REMOTE_BRAINS.get(key)
    ws = entry.get("ws") if entry else None
    relay_online = bool(ws is not None and not ws.closed and (now - entry.get("last_seen", 0)) < 90)
    if relay_online and entry:
        return web.json_response(
            {
                "ok": True,
                "online": True,
                "mode": "relay",
                "current": entry.get("current", ""),
                "voice_style": entry.get("voice_style", "natural"),
                "voice_style_custom": entry.get("voice_style_custom", ""),
                "bot_name": entry.get("bot_name", "Otto"),
                "owner_name": entry.get("owner_name", "anh Phong"),
                "external_tts": entry.get("external_tts", {}),
                "presets": entry.get("presets", []),
                "styles": entry.get("styles", []),
            },
            headers=_cors_headers(),
        )
    if EMBEDDED_BRAIN is not None:
        st = EMBEDDED_BRAIN._build_public_brain_status()
        return web.json_response(
            {
                "ok": True,
                "online": False,
                "mode": "cloud",
                "current": st["current"],
                "voice_style": st["voice_style"],
                "voice_style_custom": st["voice_style_custom"],
                "bot_name": st["bot_name"],
                "owner_name": st["owner_name"],
                "external_tts": st["external_tts"],
                "presets": st["presets"],
                "styles": st["styles"],
            },
            headers=_cors_headers(),
        )
    return web.json_response(
        {"ok": True, "online": False, "mode": "offline", "current": "", "presets": [], "styles": []},
        headers=_cors_headers(),
    )


async def handle_remote_brain_voice(request: web.Request) -> web.Response:
    global BRAIN_CMD_SEQ
    key = _check_remote_key(request)
    if not key:
        return web.json_response({"ok": False, "error": "invalid_key"}, status=403, headers=_cors_headers())

    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad_json"}, status=400, headers=_cors_headers())

    preset = str(payload.get("preset", "") or "").lower().strip()
    voice_style = payload.get("voice_style") if "voice_style" in payload else payload.get("style")
    voice_style_custom = payload.get("voice_style_custom") if "voice_style_custom" in payload else None
    external_tts = payload.get("external_tts") if isinstance(payload.get("external_tts"), dict) else None
    preview = bool(payload.get("preview", True))
    play_on_otto = bool(payload.get("play_on_otto", True))
    if not preset and voice_style is None and voice_style_custom is None and external_tts is None:
        return web.json_response({"ok": False, "error": "missing_preset"}, status=400, headers=_cors_headers())

    entry = REMOTE_BRAINS.get(key)
    ws = entry.get("ws") if entry else None
    if EMBEDDED_BRAIN is not None and _embedded_brain_ready():
        t0 = time.time()
        updated = EMBEDDED_BRAIN.apply_voice_preset(
            preset_id=preset or None,
            voice_style=str(voice_style) if voice_style is not None else None,
            voice_style_custom=str(voice_style_custom) if voice_style_custom is not None else None,
            external_tts=external_tts,
        )
        if not updated:
            return web.json_response({"ok": False, "error": "unknown_preset"}, status=400, headers=_cors_headers())
        cur = updated.get("voice_preset", "turbo")
        label = EMBEDDED_BRAIN.VOICE_PRESETS.get(cur, {}).get("label", cur)
        bot_name, owner_name = EMBEDDED_BRAIN.get_identity(updated)
        if ws is not None and not ws.closed:
            try:
                BRAIN_CMD_SEQ += 1
                m_cmd: dict[str, Any] = {"type": "cmd", "id": f"m{BRAIN_CMD_SEQ}", "action": "set_voice", "preset": cur, "preview": False}
                if voice_style is not None:
                    m_cmd["voice_style"] = voice_style
                if voice_style_custom is not None:
                    m_cmd["voice_style_custom"] = voice_style_custom
                if external_tts is not None:
                    m_cmd["external_tts"] = external_tts
                await ws.send_str(json.dumps(m_cmd, ensure_ascii=False))
            except Exception:
                pass
        preview_clip_url = ""
        engine_used = updated.get("tts_provider", "gtts")
        sample_text = ""
        delivered_otto = False
        if preview:
            http_sess = request.app.get(EMBEDDED_BRAIN.HTTP_SESSION_KEY)
            if EMBEDDED_BRAIN.ACTIVE_VOICE_PREVIEW_CB is not None:
                sample_text = f"Chào {owner_name}, em {bot_name} đã đổi sang giọng {label.split('(')[0].strip()} rồi nhé!"
                try:
                    asyncio.create_task(EMBEDDED_BRAIN.ACTIVE_VOICE_PREVIEW_CB(sample_text))
                    delivered_otto = True
                except Exception:
                    pass
            if http_sess is not None:
                try:
                    pcm_arr, engine_used, sample_text = await EMBEDDED_BRAIN.synthesize_voice_preview_pcm(http_sess, updated)
                    if pcm_arr.size > 0:
                        mp3_b = await asyncio.to_thread(_pcm24k_to_walkie_mp3, pcm_arr.astype("int16").tobytes())
                        if mp3_b:
                            cid = _store_walkie_clip(mp3_b)
                            preview_clip_url = f"{_public_base_url(request)}/remote/walkie/clip/{cid}.mp3"
                            if play_on_otto and not delivered_otto:
                                rent = REMOTE_ROBOTS.get(key)
                                rws = rent.get("ws") if rent else None
                                rst = rent.get("status", {}) if rent else {}
                                rmu = rst.get("music") if isinstance(rst, dict) else {}
                                music_busy = bool(isinstance(rmu, dict) and rmu.get("playing") and not rmu.get("paused"))
                                if rws is not None and not rws.closed and not music_busy:
                                    delivered_otto = await _send_robot_ws_fire(
                                        key, "/api/music", {"action": "play", "song": preview_clip_url}
                                    )
                except Exception as exc:
                    log.warning("Cloud voice preview synth error: %s", exc)
        return web.json_response(
            {
                "ok": True,
                "mode": "cloud",
                "current": cur,
                "label": label,
                "voice_style": updated.get("voice_style", "natural"),
                "voice_style_custom": updated.get("voice_style_custom", ""),
                "external_tts": EMBEDDED_BRAIN._public_external_tts_view(updated.get("external_tts")),
                "bot_name": bot_name,
                "owner_name": owner_name,
                "engine_used": engine_used,
                "sample_text": sample_text,
                "preview_clip_url": preview_clip_url,
                "delivered_otto": delivered_otto,
                "latency_sec": round(time.time() - t0, 2),
            },
            headers=_cors_headers(),
        )
    if ws is None or ws.closed:
        return web.json_response(
            {"ok": False, "online": False, "error": "brain_offline"},
            status=503,
            headers=_cors_headers(),
        )

    BRAIN_CMD_SEQ += 1
    cid = f"b{BRAIN_CMD_SEQ}"
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()
    BRAIN_PENDING[cid] = fut

    try:
        cmd_obj: dict[str, Any] = {"type": "cmd", "id": cid, "action": "set_voice", "preset": preset, "preview": preview}
        if voice_style is not None:
            cmd_obj["voice_style"] = voice_style
        if voice_style_custom is not None:
            cmd_obj["voice_style_custom"] = voice_style_custom
        if external_tts is not None:
            cmd_obj["external_tts"] = external_tts
        await ws.send_str(json.dumps(cmd_obj, ensure_ascii=False))
        ack = await asyncio.wait_for(fut, timeout=6.0)
        if ack.get("ok") and isinstance(ack.get("current"), str):
            entry["current"] = ack["current"]
        return web.json_response(
            {
                "ok": bool(ack.get("ok", False)),
                "current": ack.get("current", ""),
                "label": ack.get("label", ""),
                "voice_style": ack.get("voice_style", "natural"),
                "voice_style_custom": ack.get("voice_style_custom", ""),
                "external_tts": ack.get("external_tts", {}),
                "error": ack.get("error", ""),
            },
            headers=_cors_headers(),
        )
    except asyncio.TimeoutError:
        BRAIN_PENDING.pop(cid, None)
        return web.json_response({"ok": False, "error": "brain_timeout"}, status=504, headers=_cors_headers())
    except Exception as exc:
        BRAIN_PENDING.pop(cid, None)
        return web.json_response({"ok": False, "error": str(exc)}, status=502, headers=_cors_headers())


async def handle_remote_brain_identity_get(request: web.Request) -> web.Response:
    key = _check_remote_key(request)
    if not key:
        return web.json_response({"ok": False, "error": "invalid_key"}, status=403, headers=_cors_headers())
    if EMBEDDED_BRAIN is not None and _embedded_brain_ready():
        bn, on = EMBEDDED_BRAIN.get_identity()
        return web.json_response(
            {"ok": True, "mode": "cloud", "bot_name": bn, "owner_name": on},
            headers=_cors_headers(),
        )
    now = time.time()
    entry = REMOTE_BRAINS.get(key)
    ws = entry.get("ws") if entry else None
    relay_online = bool(ws is not None and not ws.closed and (now - entry.get("last_seen", 0)) < 90)
    if relay_online and entry:
        return web.json_response(
            {
                "ok": True,
                "mode": "relay",
                "bot_name": entry.get("bot_name", "Otto"),
                "owner_name": entry.get("owner_name", "anh Phong"),
            },
            headers=_cors_headers(),
        )
    return web.json_response(
        {"ok": True, "mode": "offline", "bot_name": "Otto", "owner_name": "anh Phong"},
        headers=_cors_headers(),
    )


async def handle_remote_brain_identity_post(request: web.Request) -> web.Response:
    global BRAIN_CMD_SEQ
    key = _check_remote_key(request)
    if not key:
        return web.json_response({"ok": False, "error": "invalid_key"}, status=403, headers=_cors_headers())
    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad_json"}, status=400, headers=_cors_headers())

    bot_name = payload.get("bot_name") if "bot_name" in payload else None
    owner_name = payload.get("owner_name") if "owner_name" in payload else None
    preview = bool(payload.get("preview", False))

    entry = REMOTE_BRAINS.get(key)
    ws = entry.get("ws") if entry else None
    if EMBEDDED_BRAIN is not None and _embedded_brain_ready():
        updated = EMBEDDED_BRAIN.apply_identity(
            bot_name=str(bot_name) if bot_name is not None else None,
            owner_name=str(owner_name) if owner_name is not None else None,
        )
        bn, on = EMBEDDED_BRAIN.get_identity(updated)
        if ws is not None and not ws.closed:
            try:
                BRAIN_CMD_SEQ += 1
                await ws.send_str(
                    json.dumps(
                        {"type": "cmd", "id": f"mi{BRAIN_CMD_SEQ}", "action": "set_identity", "bot_name": bn, "owner_name": on},
                        ensure_ascii=False,
                    )
                )
            except Exception:
                pass
        preview_clip_url = ""
        if preview:
            http_sess = request.app.get(EMBEDDED_BRAIN.HTTP_SESSION_KEY)
            if http_sess is not None:
                try:
                    pcm_arr, _eng, _txt = await EMBEDDED_BRAIN.synthesize_voice_preview_pcm(
                        http_sess, updated, custom_text=f"Chào {on}, từ giờ em tên là {bn} nhé!"
                    )
                    if pcm_arr.size > 0:
                        mp3_b = await asyncio.to_thread(_pcm24k_to_walkie_mp3, pcm_arr.astype("int16").tobytes())
                        if mp3_b:
                            cid = _store_walkie_clip(mp3_b)
                            preview_clip_url = f"{_public_base_url(request)}/remote/walkie/clip/{cid}.mp3"
                            rent = REMOTE_ROBOTS.get(key)
                            rws = rent.get("ws") if rent else None
                            if rws is not None and not rws.closed:
                                await _send_robot_ws_fire(key, "/api/music", {"action": "play", "song": preview_clip_url})
                except Exception:
                    pass
        return web.json_response(
            {"ok": True, "mode": "cloud", "bot_name": bn, "owner_name": on, "preview_clip_url": preview_clip_url},
            headers=_cors_headers(),
        )
    if ws is None or ws.closed:
        return web.json_response({"ok": False, "error": "brain_offline"}, status=503, headers=_cors_headers())

    BRAIN_CMD_SEQ += 1
    cid = f"i{BRAIN_CMD_SEQ}"
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()
    BRAIN_PENDING[cid] = fut
    try:
        await ws.send_str(
            json.dumps(
                {"type": "cmd", "id": cid, "action": "set_identity", "bot_name": bot_name, "owner_name": owner_name},
                ensure_ascii=False,
            )
        )
        ack = await asyncio.wait_for(fut, timeout=6.0)
        if ack.get("ok"):
            if isinstance(ack.get("bot_name"), str):
                entry["bot_name"] = ack["bot_name"]
            if isinstance(ack.get("owner_name"), str):
                entry["owner_name"] = ack["owner_name"]
        return web.json_response(
            {
                "ok": bool(ack.get("ok", False)),
                "mode": "relay",
                "bot_name": ack.get("bot_name", "Otto"),
                "owner_name": ack.get("owner_name", "anh Phong"),
            },
            headers=_cors_headers(),
        )
    except asyncio.TimeoutError:
        BRAIN_PENDING.pop(cid, None)
        return web.json_response({"ok": False, "error": "brain_timeout"}, status=504, headers=_cors_headers())
    except Exception as exc:
        BRAIN_PENDING.pop(cid, None)
        return web.json_response({"ok": False, "error": str(exc)}, status=502, headers=_cors_headers())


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

    is_readonly = (
        (path == "/api/dances" and isinstance(body, dict) and body.get("action") in ("list", "get"))
        or (path == "/api/wifi" and isinstance(body, dict) and body.get("action") == "list")
    )
    lk = _get_active_lock(key)
    client_id = str(payload.get("client_id") or request.headers.get("X-Client-Id") or "").strip()
    if lk is not None and not is_readonly and client_id != lk["holder_id"]:
        return web.json_response(
            {
                "ok": False,
                "error": "controller_locked",
                "holder_name": lk["holder_name"],
                "ttl_sec": round(max(0.0, lk["expires_at"] - time.time()), 1),
            },
            status=423,
            headers=_cors_headers(),
        )

    if path == "/api/chat":
        chat_act = str((body or {}).get("action", "toggle")).lower().strip() if isinstance(body, dict) else "toggle"
        cur_mic = _current_mic_state(key)
        now_ts = time.time()
        if chat_act == "open" and cur_mic in ("connecting", "listening", "thinking", "speaking"):
            return web.json_response(
                {"ok": True, "delivered": False, "already_open": True, "mic_state": cur_mic},
                headers=_cors_headers(),
            )
        if chat_act == "close" and cur_mic == "idle":
            return web.json_response(
                {"ok": True, "delivered": False, "already_closed": True, "mic_state": "idle"},
                headers=_cors_headers(),
            )
        if (now_ts - LAST_CHAT_CMD_TS.get(key, 0.0)) < 3.0:
            return web.json_response(
                {"ok": True, "delivered": False, "debounced": True, "mic_state": cur_mic},
                headers=_cors_headers(),
            )
        LAST_CHAT_CMD_TS[key] = now_ts
        LAST_CHAT_CMD_ACTION[key] = chat_act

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


REMOTE_WEB_HTML = """<!doctype html><html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1"><title>Otto Studio Pro · 4G Remote</title>
<style>
:root{--bg:#050811;--card:rgba(13,20,36,.9);--bd:rgba(148,163,184,.16);--cy:#22d3ee;--bl:#38bdf8;--gn:#10b981;--rd:#f43f5e;--yl:#fbbf24;--tx:#f8fafc;--mt:#94a3b8}
*{box-sizing:border-box;margin:0;padding:0}
body{background:radial-gradient(ellipse 90% 34% at 50% -4%,rgba(34,211,238,.16),transparent 62%),radial-gradient(ellipse 55% 28% at 96% 18%,rgba(16,185,129,.1),transparent 60%),var(--bg);color:var(--tx);font-family:'Segoe UI',system-ui,sans-serif;padding:13px;max-width:520px;margin:auto}
.hd{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:10px;padding:11px 13px;background:var(--card);border:1px solid rgba(34,211,238,.26);border-radius:18px;box-shadow:0 10px 28px rgba(0,0,0,.38),inset 0 1px 0 rgba(255,255,255,.07)}
.brand{display:flex;align-items:center;gap:10px;min-width:0}
.logo-box{width:40px;height:40px;border-radius:13px;background:linear-gradient(145deg,#0f213d,#071124);border:1px solid rgba(34,211,238,.42);display:flex;align-items:center;justify-content:center;flex-shrink:0;box-shadow:0 4px 16px rgba(34,211,238,.22)}
.hd b{font-size:1rem;letter-spacing:.04em;background:linear-gradient(92deg,#fff 8%,#67e8f9 55%,#34d399 100%);-webkit-background-clip:text;-webkit-text-fill-color:transparent}
.pro{font-size:9px;font-weight:900;letter-spacing:.08em;padding:2px 6px;border-radius:6px;background:rgba(34,211,238,.16);border:1px solid rgba(34,211,238,.42);color:#67e8f9;margin-left:5px;vertical-align:middle}
.st{padding:4px 10px;border-radius:99px;font-size:11px;font-weight:800;background:#1e293b}
.on{background:rgba(16,185,129,.22);color:#6ee7b7;border:1px solid rgba(52,211,153,.45)}
.off{background:rgba(244,63,94,.22);color:#fda4af;border:1px solid rgba(251,113,133,.45)}
.pills{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px}
.pill{font-size:11px;font-weight:700;padding:4px 9px;border-radius:99px;background:rgba(255,255,255,.05);border:1px solid var(--bd);color:var(--mt)}
.pill.ok{background:rgba(16,185,129,.16);border-color:rgba(52,211,153,.4);color:#6ee7b7}
.pill.bad{background:rgba(244,63,94,.16);border-color:rgba(251,113,133,.4);color:#fda4af}
.lowbat{display:none;background:rgba(244,63,94,.22);border:1px solid rgba(244,63,94,.6);color:#fecdd3;border-radius:13px;padding:9px 12px;margin-bottom:10px;font-size:12px;font-weight:700}
.card{background:var(--card);border:1px solid var(--bd);border-radius:16px;padding:12px;margin-bottom:11px;box-shadow:0 8px 24px rgba(0,0,0,.32)}
.chd{display:flex;justify-content:space-between;align-items:center;margin-bottom:9px}
h3{font-size:12px;color:var(--bl);text-transform:uppercase;letter-spacing:.04em}
.bdg{font-size:11px;font-weight:700;padding:2px 8px;border-radius:99px;background:rgba(0,240,255,.12);color:var(--cy);border:1px solid rgba(0,240,255,.28)}
.g3{display:grid;grid-template-columns:repeat(3,1fr);gap:7px}.g2{display:grid;grid-template-columns:1fr 1fr;gap:7px}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0}
.chips button{padding:6px 10px;font-size:12px;border-radius:99px}
.row{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px}
button{background:rgba(30,41,59,.85);color:var(--tx);border:1px solid var(--bd);border-radius:11px;padding:10px 7px;font-weight:700;font-size:12px;cursor:pointer}
button:active{transform:scale(.95)}
button.p{background:linear-gradient(135deg,#0284c7,#06b6d4);border:none;color:#02161f;font-weight:800}
button.d{background:rgba(244,63,94,.22);border-color:rgba(244,63,94,.5);color:#fecdd3}
button.ok{background:rgba(16,185,129,.2);border-color:rgba(52,211,153,.45);color:#a7f3d0}
button.w{background:rgba(245,158,11,.18);border-color:rgba(251,191,36,.45);color:#fde68a}
button.act{border-color:var(--cy);background:rgba(0,240,255,.2);color:var(--cy)}
input[type=text],input[type=time],select{width:100%;background:#040710;color:#fff;border:1px solid #334155;border-radius:11px;padding:10px;font-size:13px;outline:none}
input[type=time]{font-size:18px;font-weight:800;color:var(--yl);text-align:center;max-width:140px}
input[type=range]{width:100%;accent-color:var(--cy);margin:4px 0}
.np{background:rgba(0,240,255,.06);border:1px solid rgba(0,240,255,.24);border-radius:13px;padding:10px;margin-bottom:9px}
.np-t{font-size:14px;font-weight:800;color:#fff;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.np-a{font-size:11px;color:var(--bl);margin-top:2px}
.times{display:flex;justify-content:space-between;font-size:11px;color:var(--mt);margin-bottom:7px}
.wx{display:flex;justify-content:space-between;align-items:center;background:rgba(56,189,248,.1);border:1px solid rgba(56,189,248,.28);border-radius:12px;padding:10px 12px;margin-bottom:8px}
.wx-t{font-size:28px;font-weight:900;color:var(--yl)}
.sw{position:relative;display:inline-block;width:44px;height:24px;flex-shrink:0}
.sw input{opacity:0;width:0;height:0}.sl{position:absolute;inset:0;background:#1e293b;border-radius:24px;cursor:pointer}
.sl:before{content:"";position:absolute;height:18px;width:18px;left:3px;bottom:3px;background:#fff;border-radius:50%;transition:.2s}
.sw input:checked+.sl{background:#06b6d4}.sw input:checked+.sl:before{transform:translateX(20px)}
#log{font-size:12px;color:var(--mt);text-align:center;min-height:18px;margin-bottom:10px}
</style></head><body>
<div class="hd">
  <div class="brand">
    <div class="logo-box">
      <svg width="28" height="28" viewBox="0 0 40 40" fill="none"><defs><linearGradient id="og" x1="4" y1="4" x2="36" y2="36" gradientUnits="userSpaceOnUse"><stop offset="0%" stop-color="#67e8f9"/><stop offset="55%" stop-color="#22d3ee"/><stop offset="100%" stop-color="#34d399"/></linearGradient></defs><line x1="20" y1="3.5" x2="20" y2="9" stroke="url(#og)" stroke-width="2.4" stroke-linecap="round"/><circle cx="20" cy="3.5" r="2.2" fill="#67e8f9"/><rect x="3.5" y="16" width="3.2" height="9" rx="1.6" fill="url(#og)"/><rect x="33.3" y="16" width="3.2" height="9" rx="1.6" fill="url(#og)"/><rect x="7" y="9" width="26" height="23" rx="8.5" fill="#071226" stroke="url(#og)" stroke-width="2.2"/><rect x="10.5" y="13.5" width="19" height="12.5" rx="4.5" fill="#020612" stroke="rgba(103,232,249,.35)" stroke-width="1"/><path d="M13.8 19.6c0-1.6 1.2-2.6 2.5-2.6s2.5 1 2.5 2.6" stroke="#67e8f9" stroke-width="2.2" stroke-linecap="round"/><path d="M21.2 19.6c0-1.6 1.2-2.6 2.5-2.6s2.5 1 2.5 2.6" stroke="#34d399" stroke-width="2.2" stroke-linecap="round"/><path d="M17.2 28.4c1.5 1.2 4.1 1.2 5.6 0" stroke="#67e8f9" stroke-width="1.8" stroke-linecap="round"/></svg>
    </div>
    <div><b>OTTO STUDIO</b><span class="pro">4G PRO</span><div style="font-size:11px;color:var(--mt)">By Phong &bull; Lọc Âm DSP &bull; YouTube &bull; Cloud 24/7</div></div>
  </div>
  <span id="st" class="st off">OFFLINE</span>
</div>
<div class="pills">
  <span class="pill" id="pill-pc">PC Nhạc :5005: --</span>
  <span class="pill" id="pill-br">Siêu Não :8000: --</span>
  <span class="pill" id="pill-vol">Loa: --%</span>
</div>
<div class="lowbat" id="lowbat">⚠️ Pin Otto yếu (&lt;15%) — hãy cắm sạc ngay!</div>
<div id="log">Đang kết nối Otto Cloud 4G...</div>

<div class="card">
  <div class="chd"><h3>Đang phát &amp; Nhạc YouTube</h3><span class="bdg" id="np-st">Đang dừng</span></div>
  <div class="np">
    <div class="np-t" id="np-t">Chưa phát bài nào</div>
    <div class="np-a" id="np-a">Dán link youtube.com / youtu.be hoặc nhập tên bài hát</div>
    <input id="np-sk" type="range" min="0" max="100" value="0" oninput="v('np-pos',fmtSec(this.value))" onchange="doSeek(this.value)">
    <div class="times"><span id="np-pos">00:00</span><span id="np-dur">00:00</span></div>
    <div class="g3">
      <button onclick="seekRel(-15)">⏪ -15s</button>
      <button class="p" id="np-pb" onclick="togglePause()">Tạm dừng</button>
      <button onclick="seekRel(15)">+15s ⏩</button>
    </div>
  </div>
  <input id="song" type="text" placeholder="Nhập tên bài hát HOẶC dán link YouTube (youtube.com / youtu.be)..." style="margin-bottom:8px">
  <div class="g2" style="margin-bottom:6px">
    <button class="p" onclick="playMusic()">Phát nhạc</button>
    <button class="d" onclick="cmd('/api/music',{action:'stop'})">Tắt nhạc</button>
  </div>
  <div class="chips">
    <button onclick="quickSong('Lạc Trôi')">Lạc Trôi</button>
    <button onclick="quickSong('See Tình')">See Tình</button>
    <button onclick="quickSong('Shape of You')">Shape of You</button>
    <button class="ok" onclick="quickSong('lofi')">Lo-Fi</button>
    <button onclick="cmd('/api/soul',{volume:35})">Loa 35%</button>
    <button onclick="cmd('/api/soul',{volume:75})">Loa 75%</button>
  </div>
</div>

<div class="card">
  <div class="chd"><h3>Di chuyển &amp; Gọi Mic</h3><span class="bdg">4G Relay</span></div>
  <div class="g3">
    <button onclick="cmd('/api/action',{action:'hiphop',steps:3,speed:640,amount:22})">Hip-Hop</button>
    <button class="p" onclick="cmd('/api/action',{action:'walk',steps:3,speed:800,direction:1,amount:24})">TIẾN</button>
    <button class="ok" onclick="cmd('/api/chat',{})">GỌI MIC</button>
    <button onclick="cmd('/api/action',{action:'turn',steps:3,speed:820,direction:1,amount:24})">TRÁI</button>
    <button class="d" onclick="cmd('/api/action',{action:'stop'})">DỪNG</button>
    <button onclick="cmd('/api/action',{action:'turn',steps:3,speed:820,direction:-1,amount:24})">PHẢI</button>
    <button onclick="cmd('/api/action',{action:'party',steps:3,speed:520,amount:22})">Party</button>
    <button onclick="cmd('/api/action',{action:'walk',steps:3,speed:800,direction:-1,amount:24})">LÙI</button>
    <button class="p" onclick="cmd('/api/action',{action:'home'})">HOME</button>
  </div>
</div>

<div class="card">
  <div class="chd"><h3>Mặt EMO biểu cảm</h3><span class="bdg" id="p-emo">--</span></div>
  <div class="g3">
    <button class="d" onclick="cmd('/api/emotion',{emotion:'furious'})">Nổi điên</button>
    <button class="p" onclick="cmd('/api/emotion',{emotion:'sulk'})">Dỗi hờn</button>
    <button class="d" onclick="cmd('/api/emotion',{emotion:'dead'})">Xỉu X_X</button>
    <button class="ok" onclick="cmd('/api/emotion',{emotion:'smug'})">Cười đểu</button>
    <button class="w" onclick="cmd('/api/emotion',{emotion:'scared'})">Hoảng sợ</button>
    <button class="p" onclick="cmd('/api/emotion',{emotion:'pleading'})">Mắt cún</button>
    <button class="p" onclick="cmd('/api/emotion',{emotion:'loving'})">Thả tim</button>
    <button class="p" onclick="cmd('/api/emotion',{emotion:'laughing'})">Cười lăn</button>
    <button class="p" onclick="cmd('/api/emotion',{emotion:'cool'})">Ngầu lòi</button>
  </div>
</div>

<div class="card">
  <div class="chd"><h3>Báo thức giờ VN (5 Kiểu Chuông)</h3><span class="bdg" id="alm-st">Đang tắt</span></div>
  <div class="row">
    <input id="alm-time" type="time" value="07:00">
    <span style="flex:1;font-size:12px">Bật báo thức Otto</span>
    <label class="sw"><input id="alm-en" type="checkbox" onchange="saveAlarm(false)"><span class="sl"></span></label>
  </div>
  <div class="chips">
    <button id="at-radar" class="act" onclick="pickAlarm('radar')">Radar</button>
    <button id="at-morning" onclick="pickAlarm('morning')">Bình minh</button>
    <button id="at-bell" onclick="pickAlarm('bell')">Cổ điển</button>
    <button id="at-cyber" onclick="pickAlarm('cyber')">Cyber</button>
    <button id="at-siren" onclick="pickAlarm('siren')">Siren</button>
  </div>
  <div class="g3">
    <button class="p" onclick="saveAlarm(true)">Lưu giờ</button>
    <button class="w" onclick="alarmAct('test')">Thử kêu to</button>
    <button class="d" onclick="alarmAct('stop')">Tắt chuông</button>
  </div>
</div>

<div class="card">
  <div class="chd"><h3>Thời tiết 16 Thành Phố VN</h3><span class="bdg" id="wx-clock">--:-- VN</span></div>
  <div class="wx">
    <div>
      <div style="font-weight:800;font-size:14px" id="wx-city-lbl">Hà Nội</div>
      <div style="font-size:12px;color:#bae6fd" id="wx-desc">Đang tải...</div>
      <div style="font-size:11px;color:var(--mt)" id="wx-meta">Ẩm --% &bull; Gió -- km/h &bull; Mưa --%</div>
    </div>
    <div class="wx-t" id="wx-temp">--°C</div>
  </div>
  <div class="row" style="margin-bottom:0">
    <select id="wx-city" onchange="loadWeather(this.value)">
      <option value="hanoi">Hà Nội</option><option value="hcm">TP. Hồ Chí Minh</option>
      <option value="danang">Đà Nẵng</option><option value="haiphong">Hải Phòng</option>
      <option value="cantho">Cần Thơ</option><option value="nhatrang">Nha Trang</option>
      <option value="dalat">Đà Lạt</option><option value="hue">Huế</option>
      <option value="bacninh">Bắc Ninh</option><option value="halong">Hạ Long</option>
      <option value="vungtau">Vũng Tàu</option><option value="vinh">TP. Vinh</option>
      <option value="thanhhoa">Thanh Hóa</option><option value="thainguyen">Thái Nguyên</option>
      <option value="namdinh">Nam Định</option><option value="phuquoc">Phú Quốc</option>
    </select>
    <button class="p" style="white-space:nowrap;padding:10px 12px" onclick="syncCityToOtto()">Đồng bộ Otto</button>
  </div>
</div>

<div class="card">
  <div class="chd"><h3>Tên Bot &amp; Chủ nhân</h3><span class="bdg" id="id-st">Otto • anh Phong</span></div>
  <div class="g2" style="margin-bottom:7px">
    <input id="id-bot" type="text" placeholder="Tên Bot (VD: Otto, Misa)">
    <input id="id-owner" type="text" placeholder="Tên Chủ nhân (VD: anh Phong)">
  </div>
  <button class="p" style="width:100%" onclick="saveIdentity4g()">Lưu tên Bot &amp; Chủ nhân</button>
</div>

<div class="card">
  <div class="chd"><h3>Giọng nói AI &amp; Bắt chước phong cách</h3><span class="bdg" id="vc-st">Đang kiểm tra</span></div>
  <div class="g2" style="margin-bottom:8px">
    <button id="vc-turbo" onclick="setVoice4g('turbo')">Nữ Siêu tốc</button>
    <button id="vc-nam" onclick="setVoice4g('nam')">Nam Trầm Nhanh</button>
    <button id="vc-cute" onclick="setVoice4g('cute')">Robot Cute</button>
    <button id="vc-puck" onclick="setVoice4g('puck')">Gemini Puck (Nam)</button>
    <button id="vc-charon" onclick="setVoice4g('charon')">Gemini Charon (Trầm)</button>
    <button id="vc-aoede" onclick="setVoice4g('aoede')">Gemini Aoede (Nữ ấm)</button>
    <button id="vc-kore" onclick="setVoice4g('kore')">Gemini Kore (Nữ sáng)</button>
    <button id="vc-zephyr" onclick="setVoice4g('zephyr')">Gemini Zephyr</button>
    <button id="vc-hoaimy_hd" onclick="setVoice4g('hoaimy_hd')">Edge Hoài My</button>
    <button id="vc-namminh_hd" onclick="setVoice4g('namminh_hd')">Edge Nam Minh</button>
  </div>
  <div class="row">
    <select id="vc-style" onchange="setStyle4g()">
      <option value="natural">Phong cách AI: Tự nhiên vui vẻ</option>
      <option value="southern">Phong cách AI: Miền Nam ngọt ngào</option>
      <option value="northern">Phong cách AI: Hà Nội truyền cảm</option>
      <option value="mc">Phong cách AI: MC sôi động</option>
      <option value="kid">Phong cách AI: Trẻ con tinh nghịch</option>
      <option value="whisper">Phong cách AI: Thì thầm êm dịu</option>
      <option value="story">Phong cách AI: Kể chuyện cổ tích</option>
      <option value="roast">Phong cách AI: Cà khịa lầy lội</option>
      <option value="robot">Phong cách AI: Robot Sci-Fi</option>
    </select>
  </div>
</div>

<div class="card">
  <div class="chd"><h3>Lọc Âm Studio DSP (Trong trẻo &amp; Chống rè)</h3><span class="bdg" id="af-st">Trong trẻo</span></div>
  <div class="g2">
    <button id="af-1" class="act" onclick="setAf4g(1)">✨ Trong trẻo ★</button>
    <button id="af-2" onclick="setAf4g(2)">🎵 Ấm áp (Nhạc)</button>
    <button id="af-3" onclick="setAf4g(3)">🗣 Giọng rõ chữ</button>
    <button id="af-0" onclick="setAf4g(0)">🔈 Gốc (Tắt lọc)</button>
  </div>
</div>

<div class="card">
  <div class="chd"><h3>Trí tuệ Phản biện &amp; Nhại Giọng Chủ Nhân</h3><span class="bdg" id="bm-st">Thông minh ★</span></div>
  <div style="font-size:11px;color:var(--mt);margin-bottom:6px">Mức độ phân tích logic, thuật toán &amp; phản biện:</div>
  <div class="g3" style="margin-bottom:10px">
    <button id="tm-fast" onclick="setThink4g('fast')">⚡ Siêu tốc</button>
    <button id="tm-smart" class="act" onclick="setThink4g('smart')">🧠 Thông minh ★</button>
    <button id="tm-expert" onclick="setThink4g('expert')">🔬 Chuyên gia</button>
  </div>
  <div style="font-size:11px;color:var(--mt);margin-bottom:6px">Tách giọng Mic &amp; Nhại lại giọng thật của anh (0.25s):</div>
  <div class="g3" style="margin-bottom:6px">
    <button id="mm-off" class="act" onclick="setMimic4g('off')">Tắt nhại</button>
    <button id="mm-cute" onclick="setMimic4g('cute')">🦜 Nhại Cute</button>
    <button id="mm-exact" onclick="setMimic4g('exact')">🎙 Nhại Y Hệt</button>
    <button id="mm-robot" onclick="setMimic4g('robot')">🤖 Nhại Robot</button>
    <button id="mm-deep" onclick="setMimic4g('deep')">🔊 Nhại Trầm</button>
    <button class="ok" onclick="window.open('/remote/brain/owner_sample.wav?key='+encodeURIComponent(KEY),'_blank')">⬇ Mẫu WAV</button>
  </div>
</div>

<div class="card">
  <div class="chd"><h3>Kho Kiến Thức Riêng (Nạp Online &lt;1 giây)</h3><span class="bdg" id="kb-cnt">0 mục</span></div>
  <input id="kb-title" type="text" placeholder="Tiêu đề (VD: Lịch làm việc, Quy tắc, Kiến thức kỹ thuật...)" style="margin-bottom:6px">
  <textarea id="kb-body" rows="3" placeholder="Dán nội dung kiến thức, ghi chú, thông số hoặc lập luận muốn Otto học ngay lập tức..." style="width:100%;background:#040710;color:#fff;border:1px solid #334155;border-radius:11px;padding:10px;font-size:13px;outline:none;margin-bottom:8px;font-family:inherit"></textarea>
  <div class="g2" style="margin-bottom:8px">
    <button class="p" onclick="addKb4g()">Nạp kiến thức ngay</button>
    <button class="d" onclick="clearKb4g()">Xóa toàn bộ kho</button>
  </div>
  <div id="kb-list" style="font-size:12px;color:var(--mt);display:flex;flex-direction:column;gap:6px"></div>
</div>

<div class="card">
  <div class="chd"><h3>Quản lý Wi-Fi Otto (Mang đi / Về quê)</h3><span class="bdg" id="wf-cur">Wi-Fi: --</span></div>
  <div class="sub" id="wf-saved" style="margin-bottom:8px">Đã lưu: --</div>
  <div class="row" style="margin-bottom:6px">
    <input id="wf-ssid" placeholder="Tên Wi-Fi 2.4 GHz ở nhà/quê">
    <input id="wf-pass" placeholder="Mật khẩu Wi-Fi">
  </div>
  <div class="g2">
    <button class="ok" onclick="addWifi4g(false)">Lưu sẵn Wi-Fi</button>
    <button class="p" onclick="addWifi4g(true)">Lưu &amp; Nối ngay</button>
    <button class="w" onclick="wifiAp4g('ap_mode')">Mở AP Otto-WiFi</button>
    <button class="d" onclick="wifiAp4g('forget_current_and_ap')">Ngắt Wi-Fi (Test về quê)</button>
  </div>
</div>

<script>
const $=id=>document.getElementById(id);
const v=(id,x)=>{const el=$(id);if(el)el.textContent=x;};
const KEY=new URLSearchParams(location.search).get('key')||'phong-otto';
const TONES=['radar','morning','bell','cyber','siren'];
const VOICES=['turbo','nam','cute','puck','charon','aoede','kore','zephyr','hoaimy_hd','namminh_hd','external'];
let curTone='radar',previewAud=null;
function fmtSec(s){s=Math.max(0,Math.floor(s||0));return String(Math.floor(s/60)).padStart(2,'0')+':'+String(s%60).padStart(2,'0');}
function markTone(t){curTone=TONES.includes(t)?t:'radar';TONES.forEach(k=>{const el=$('at-'+k);if(el)el.classList.toggle('act',k===curTone);});}
function markVoice(p){VOICES.forEach(k=>{const el=$('vc-'+k);if(el)el.classList.toggle('act',k===p);});}
function playPreviewUrl(u){if(!u)return;try{if(previewAud){previewAud.pause();previewAud=null;}previewAud=new Audio(u);previewAud.play().catch(()=>{});}catch(e){}}
async function sync(){
  try{
    const r=await fetch('/remote/status?key='+encodeURIComponent(KEY));
    const d=await r.json();
    const el=$('st');
    const pcP=$('pill-pc'),brP=$('pill-br');
    pcP.textContent='PC Nhạc :5005: '+(d.pc_music_online?'ONLINE':'OFF');
    pcP.className='pill '+(d.pc_music_online?'ok':'bad');
    brP.textContent=d.brain_mode==='cloud'?'Siêu Não: Cloud 24/7':('Siêu Não :8000: '+(d.brain_online?'ONLINE':'OFF'));
    brP.className='pill '+(d.brain_online?'ok':'bad');
    v('vc-st',d.brain_online?('ONLINE'+(d.brain_voice?' • '+d.brain_voice:'')):'PC Brain OFF');
    if(d.brain_voice)markVoice(d.brain_voice);
    if(d.brain_style&&$('vc-style')&&document.activeElement!==$('vc-style'))$('vc-style').value=d.brain_style;
    if(d.bot_name||d.owner_name){
      v('id-st',(d.bot_name||'Otto')+' • '+(d.owner_name||'anh Phong'));
      if($('id-bot')&&document.activeElement!==$('id-bot'))$('id-bot').value=d.bot_name||'Otto';
      if($('id-owner')&&document.activeElement!==$('id-owner'))$('id-owner').value=d.owner_name||'anh Phong';
    }
    if(d.online&&d.status){
      const s=d.status;
      const bat=s.battery??'--';
      el.textContent='ONLINE | Pin '+bat+'%'+(s.charging?'+':'');
      el.className='st on';
      const low=(typeof s.battery==='number'&&s.battery<15&&!s.charging);
      $('lowbat').style.display=low?'block':'none';
      if(low)$('lowbat').textContent='⚠️ Pin Otto yếu còn '+s.battery+'% — hãy cắm sạc ngay!';
      v('pill-vol','Loa: '+(s.volume??'--')+'%');
      v('p-emo',s.emotion||'--');
      v('log','IP nhà: '+(s.ip||'-')+' | Wi-Fi: '+(s.ssid||'-')+' ('+(s.rssi??'-')+' dBm)'+(s.dancing?' | Đang nhảy':''));
      if(s.ssid)v('wf-cur',s.ssid);
      if(Array.isArray(s.saved_ssids))v('wf-saved','Đã lưu ('+s.saved_ssids.length+'): '+(s.saved_ssids.join(', ')||'Chưa có'));
      if(typeof s.audio_filter==='number'){
        const afNames=['Gốc','Trong trẻo ★','Ấm áp','Giọng rõ chữ'];
        v('af-st',afNames[s.audio_filter]||'Trong trẻo');
        [0,1,2,3].forEach(i=>{const b=$('af-'+i);if(b)b.classList.toggle('act',i===s.audio_filter);});
      }
      if(s.music){
        const m=s.music;
        v('np-t',m.playing?(m.title||'Đang phát nhạc...'):'Chưa phát bài nào');
        v('np-a',m.playing?((m.artist||'Otto Studio EQ')+(m.seekable?' • Tua nhanh OK':' • Trực tiếp')):'Dán link youtube.com / youtu.be hoặc nhập tên bài');
        v('np-st',m.playing?(m.paused?'Tạm dừng':'Đang phát'):'Đang dừng');
        v('np-pb',(m.playing&&m.paused)?'Phát tiếp':'Tạm dừng');
        const posS=Math.floor((m.position_ms||0)/1000),durS=Math.floor((m.duration_ms||0)/1000);
        if(document.activeElement!==$('np-sk')){$('np-sk').max=Math.max(durS,posS,1);$('np-sk').value=Math.min(posS,+$('np-sk').max);v('np-pos',fmtSec(posS));}
        v('np-dur',durS>0?fmtSec(durS):'LIVE');
      }
      if(s.alarm){
        const hh=String(s.alarm.hour??7).padStart(2,'0'),mm=String(s.alarm.minute??0).padStart(2,'0');
        if(document.activeElement!==$('alm-en'))$('alm-en').checked=!!s.alarm.enabled;
        if(document.activeElement!==$('alm-time'))$('alm-time').value=hh+':'+mm;
        if(s.alarm.tone)markTone(s.alarm.tone);
        v('alm-st',s.alarm.ringing?'ĐANG KÊU!':(s.alarm.enabled?('Bật '+hh+':'+mm):'Đang tắt'));
      }
      if(s.soul&&s.soul.weather_city&&document.activeElement!==$('wx-city'))$('wx-city').value=s.soul.weather_city;
    }else{
      el.textContent='OFFLINE';el.className='st off';
      $('lowbat').style.display='none';
    }
  }catch(e){}
}
async function cmd(path,body){
  v('log','Đang gửi lệnh 4G...');
  try{
    const r=await fetch('/remote/cmd?key='+encodeURIComponent(KEY),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path,body})});
    const d=await r.json();
    v('log',d.ok?('Đã gửi OK: '+path):('Lỗi: '+(d.error||'offline')));
    setTimeout(sync,450);
    return d;
  }catch(e){v('log','Lỗi mạng');return {ok:false};}
}
function playMusic(){const q=$('song').value.trim();if(!q){v('log','Vui lòng nhập tên bài hát hoặc dán link YouTube!');return;}cmd('/api/music',{action:'play',song:q});}
function setAf4g(m){[0,1,2,3].forEach(i=>{const b=$('af-'+i);if(b)b.classList.toggle('act',i===m);});cmd('/api/soul',{audio_filter:m});}
function markBrainModes(tm,mm){
  ['fast','smart','expert'].forEach(k=>{const b=$('tm-'+k);if(b)b.classList.toggle('act',k===tm);});
  ['off','cute','exact','robot','deep'].forEach(k=>{const b=$('mm-'+k);if(b)b.classList.toggle('act',k===mm);});
  const tn={fast:'Siêu tốc',smart:'Thông minh ★',expert:'Chuyên gia'}[tm]||tm;
  v('bm-st',mm&&mm!=='off'?(tn+' • Nhại '+mm):tn);
}
async function setThink4g(tm){
  const r=await fetch('/remote/brain/mode?key='+encodeURIComponent(KEY),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({think_mode:tm})});
  const d=await r.json();if(d.ok){markBrainModes(d.think_mode,d.mimic_mode);v('log','Đã đổi tư duy AI: '+d.think_mode);}
}
async function setMimic4g(mm){
  const r=await fetch('/remote/brain/mode?key='+encodeURIComponent(KEY),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mimic_mode:mm})});
  const d=await r.json();if(d.ok){markBrainModes(d.think_mode,d.mimic_mode);v('log',mm==='off'?'Đã tắt nhại giọng, quay lại Otto AI':'Đã bật Nhại Giọng ('+mm+') — anh nói thử đi!');}
}
async function loadKb4g(){
  try{
    const r=await fetch('/remote/brain/knowledge?key='+encodeURIComponent(KEY));
    const d=await r.json();
    if(!d.ok)return;
    markBrainModes(d.think_mode||'smart',d.mimic_mode||'off');
    v('kb-cnt',(d.count||0)+' mục');
    const box=$('kb-list');if(!box)return;
    if(!d.items||!d.items.length){box.innerHTML='<div>Chưa có kiến thức nạp riêng. Dán vào trên là Otto nhớ ngay trong &lt;1 giây!</div>';return;}
    box.innerHTML=d.items.map(it=>'<div style="background:rgba(255,255,255,.04);border:1px solid var(--bd);border-radius:10px;padding:8px;display:flex;justify-content:space-between;gap:8px;align-items:flex-start"><div style="min-width:0;flex:1"><b style="color:#67e8f9;font-size:12px">'+it.title.replace(/</g,'&lt;')+'</b><div style="font-size:11px;color:var(--mt);margin-top:2px">'+it.content.slice(0,140).replace(/</g,'&lt;')+(it.content.length>140?'...':'')+'</div></div><button class="d" style="padding:4px 8px;font-size:11px" onclick="delKb4g(\''+it.id+'\')">Xóa</button></div>').join('');
  }catch(e){}
}
async function addKb4g(){
  const title=$('kb-title').value.trim()||'Kiến thức mới',content=$('kb-body').value.trim();
  if(!content){v('log','Hãy dán nội dung kiến thức trước!');return;}
  const r=await fetch('/remote/brain/knowledge?key='+encodeURIComponent(KEY),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'add',title,content})});
  const d=await r.json();
  if(d.ok){$('kb-title').value='';$('kb-body').value='';v('log','Đã nạp kiến thức vào Otto ngay lập tức!');loadKb4g();}
}
async function delKb4g(id){
  await fetch('/remote/brain/knowledge?key='+encodeURIComponent(KEY),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'delete',id})});
  loadKb4g();
}
async function clearKb4g(){
  if(!confirm('Xóa toàn bộ kho kiến thức đã nạp?'))return;
  await fetch('/remote/brain/knowledge?key='+encodeURIComponent(KEY),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'clear'})});
  loadKb4g();
}
loadKb4g();
function quickSong(q){$('song').value=q;playMusic();}
function doSeek(s){cmd('/api/music',{action:'seek',sec:parseInt(s,10)||0});}
function seekRel(d){cmd('/api/music',{action:'seek_rel',delta:d});}
function togglePause(){cmd('/api/music',{action:'toggle_pause'});}
function pickAlarm(t){markTone(t);cmd('/api/alarm',{action:'preview',tone:t});}
function saveAlarm(forceOn){
  const p=($('alm-time').value||'07:00').split(':');
  const h=parseInt(p[0]||'7',10),m=parseInt(p[1]||'0',10);
  if(forceOn)$('alm-en').checked=true;
  cmd('/api/alarm',{action:'set',enabled:$('alm-en').checked,hour:h,minute:m,tone:curTone});
}
function alarmAct(a){cmd('/api/alarm',{action:a,tone:curTone});}
function addWifi4g(doReboot){
  const ssid=$('wf-ssid').value.trim(),password=$('wf-pass').value;
  if(!ssid){v('log','Vui lòng nhập tên Wi-Fi 2.4 GHz!');return;}
  cmd('/api/wifi',{action:'add',ssid,password,reboot:!!doReboot}).then(d=>{if(d&&d.ok){$('wf-ssid').value='';$('wf-pass').value='';}});
}
function wifiAp4g(action){
  const msg=action==='forget_current_and_ap'
    ?'Ngắt & quên Wi-Fi hiện tại để Otto mở AP Otto-WiFi-XXXX (test mang về quê)?'
    :'Đưa Otto vào chế độ phát Wi-Fi Otto-WiFi-XXXX (192.168.4.1)?';
  if(!confirm(msg))return;
  cmd('/api/wifi',{action});
}
async function loadWeather(c){
  const city=c||$('wx-city').value||'hanoi';
  try{
    const r=await fetch('/weather?city='+encodeURIComponent(city));
    const w=await r.json();
    if(!w.ok)return;
    v('wx-clock',w.vn_time+' • '+w.vn_date);
    v('wx-city-lbl',w.city);
    v('wx-temp',Math.round(w.temp)+'°C');
    v('wx-desc',w.desc);
    v('wx-meta','Ẩm '+w.humidity+'% • Gió '+w.wind_kmh+'km/h • '+w.lo+'°/'+w.hi+'° • Mưa '+w.rain_prob+'%');
  }catch(e){}
}
async function syncCityToOtto(){
  const city=$('wx-city').value||'hanoi';
  await loadWeather(city);
  await cmd('/api/soul',{weather_city:city,display_mode:1});
}
async function loadVoices4g(){
  try{
    const r=await fetch('/remote/brain/voices?key='+encodeURIComponent(KEY));
    const d=await r.json();
    if(d.ok&&d.current)markVoice(d.current);
    if(d.ok&&d.voice_style&&$('vc-style'))$('vc-style').value=d.voice_style;
    if(d.ok&&(d.bot_name||d.owner_name)){
      v('id-st',(d.bot_name||'Otto')+' • '+(d.owner_name||'anh Phong'));
      if($('id-bot'))$('id-bot').value=d.bot_name||'Otto';
      if($('id-owner'))$('id-owner').value=d.owner_name||'anh Phong';
    }
  }catch(e){}
}
async function setVoice4g(preset){
  markVoice(preset);
  v('log','Đang đổi giọng AI & tạo bản nghe thử...');
  try{
    const st=$('vc-style')?$('vc-style').value:'natural';
    const r=await fetch('/remote/brain/voice?key='+encodeURIComponent(KEY),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({preset,voice_style:st,preview:true})});
    const d=await r.json();
    if(d.ok){
      markVoice(d.current||preset);
      v('log','Đã đổi giọng: '+(d.label||preset)+(d.engine_used?' ['+d.engine_used+']':''));
      if(d.preview_clip_url)playPreviewUrl(d.preview_clip_url);
    }else v('log','Lỗi đổi giọng 4G: '+(d.error||'brain_offline'));
  }catch(e){v('log','Lỗi mạng 4G');}
}
async function setStyle4g(){
  const st=$('vc-style')?$('vc-style').value:'natural';
  v('log','Đang đổi phong cách AI...');
  try{
    const r=await fetch('/remote/brain/voice?key='+encodeURIComponent(KEY),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice_style:st,preview:true})});
    const d=await r.json();
    if(d.ok){
      v('log','Phong cách AI: '+st+(d.engine_used?' ['+d.engine_used+']':''));
      if(d.preview_clip_url)playPreviewUrl(d.preview_clip_url);
    }
  }catch(e){v('log','Lỗi đổi phong cách');}
}
async function saveIdentity4g(){
  const bn=($('id-bot')?$('id-bot').value:'').trim(), on=($('id-owner')?$('id-owner').value:'').trim();
  v('log','Đang lưu tên Bot & Chủ nhân...');
  try{
    const r=await fetch('/remote/brain/identity?key='+encodeURIComponent(KEY),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({bot_name:bn,owner_name:on,preview:true})});
    const d=await r.json();
    if(d.ok){
      v('id-st',d.bot_name+' • '+d.owner_name);
      v('log','Đã lưu: '+d.bot_name+' của '+d.owner_name);
      if(d.preview_clip_url)playPreviewUrl(d.preview_clip_url);
    }else v('log','Lỗi lưu tên: '+(d.error||'fail'));
  }catch(e){v('log','Lỗi mạng');}
}
sync();loadWeather('hanoi');loadVoices4g();setInterval(sync,4000);
</script></body></html>"""


async def handle_remote_ui(_request: web.Request) -> web.Response:
    return web.Response(text=REMOTE_WEB_HTML, content_type="text/html", charset="utf-8")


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


PREWARM_TASK_KEY = web.AppKey("prewarm_task", asyncio.Task)
CLOUD_KEEPALIVE_TASK_KEY = web.AppKey("cloud_keepalive_task", asyncio.Task)


def _http_ping_sync(url: str, method: str = "GET", timeout: float = 6.0) -> None:
    try:
        data = b"{}" if method == "POST" else None
        hdrs = {"User-Agent": "OttoPC-KeepAlive/3.0"}
        if data is not None:
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read(256)
    except Exception:
        pass


async def _pc_cloud_keepalive_loop() -> None:
    cloud_url = os.environ.get("OTTO_CLOUD_URL", "https://otto-youtube-cloud.onrender.com").rstrip("/")
    health_url = f"{cloud_url}/health"
    ping_url = f"{cloud_url}/remote/pc_ping?key={urllib.parse.quote(REMOTE_KEY)}"
    try:
        await asyncio.sleep(5.0)
        tick = 0
        while True:
            await asyncio.to_thread(_http_ping_sync, ping_url, "POST", 6.0)
            if tick % 5 == 0:
                await asyncio.to_thread(_http_ping_sync, health_url, "GET", 6.0)
            tick += 1
            await asyncio.sleep(120.0)
    except asyncio.CancelledError:
        raise


async def _prewarm_popular_songs(app: web.Application) -> None:
    async def _job():
        await asyncio.sleep(2.0)
        for q in ("Shape of You", "Lạc Trôi", "Em Của Ngày Hôm Qua", "See Tình", "Faded Alan Walker"):
            try:
                p = await _resolve_best_song_async(q)
                if p:
                    SEARCH_CACHE[q.lower()] = (time.time(), p)
                    log.info("Pre-cached song: '%s' -> [%s] %s", q, p["source"], p["title"])
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
        try:
            WEATHER_CACHE["hanoi"] = (time.time(), await asyncio.to_thread(_fetch_vn_weather_sync, "hanoi"))
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
    app[PREWARM_TASK_KEY] = asyncio.create_task(_job())
    if not os.environ.get("RENDER"):
        app[CLOUD_KEEPALIVE_TASK_KEY] = asyncio.create_task(_pc_cloud_keepalive_loop())


async def _on_shutdown(_app: web.Application) -> None:
    for store in (REMOTE_ROBOTS, REMOTE_BRAINS):
        for entry in list(store.values()):
            ws = entry.get("ws")
            if ws is not None and not ws.closed:
                try:
                    await ws.close()
                except Exception:
                    pass


async def _on_cleanup(app: web.Application) -> None:
    for key in (PREWARM_TASK_KEY, CLOUD_KEEPALIVE_TASK_KEY):
        t = app.get(key)
        if t:
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass


async def handle_walkie_send(request: web.Request) -> web.Response:
    key = _check_remote_key(request)
    if not key:
        return web.json_response({"ok": False, "error": "invalid_key"}, status=403, headers=_cors_headers())

    ctype = (request.headers.get("Content-Type") or "").lower()
    raw_audio = b""
    sender = "Bố Phong"
    emotion = "loving"
    action = "wave"
    if "application/json" in ctype:
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "bad_json"}, status=400, headers=_cors_headers())
        b64 = str(payload.get("audio_b64", "")).strip()
        if "," in b64 and b64.startswith("data:"):
            b64 = b64.split(",", 1)[1]
        try:
            raw_audio = base64.b64decode(b64) if b64 else b""
        except Exception:
            return web.json_response({"ok": False, "error": "bad_base64"}, status=400, headers=_cors_headers())
        sender = str(payload.get("sender", sender)).strip()[:36] or sender
        emotion = str(payload.get("emotion", emotion)).strip()[:24] or "loving"
        action = str(payload.get("action", action)).strip()[:24] or "wave"
    else:
        raw_audio = await request.read()

    if len(raw_audio) < 64:
        return web.json_response({"ok": False, "error": "empty_audio"}, status=400, headers=_cors_headers())

    mp3_bytes = await asyncio.to_thread(_transcode_to_walkie_mp3, raw_audio)
    if not mp3_bytes:
        return web.json_response({"ok": False, "error": "transcode_failed"}, status=422, headers=_cors_headers())

    clip_id = _store_walkie_clip(mp3_bytes)
    clip_url = f"{_public_base_url(request)}/remote/walkie/clip/{clip_id}.mp3"

    delivered = False
    if REMOTE_ROBOTS.get(key) and REMOTE_ROBOTS[key].get("ws") and not REMOTE_ROBOTS[key]["ws"].closed:
        await _send_robot_ws_fire(key, "/api/emotion", {"emotion": emotion})
        await _send_robot_ws_fire(key, "/api/action", {"action": action, "steps": 1, "speed": 650, "amount": 0})
        delivered = await _send_robot_ws_fire(key, "/api/music", {"action": "play", "song": clip_url})
        log.info("Walkie-Talkie sent to Otto (%s -> %s, %d B, delivered=%s)", sender, clip_id, len(mp3_bytes), delivered)

    return web.json_response(
        {
            "ok": True,
            "clip_id": clip_id,
            "clip_url": clip_url,
            "bytes": len(mp3_bytes),
            "delivered": delivered,
            "sender": sender,
        },
        headers=_cors_headers(),
    )


async def handle_walkie_clip(request: web.Request) -> web.Response:
    raw_id = request.match_info.get("clip_id", "").strip()
    clip_id = raw_id[:-4] if raw_id.endswith(".mp3") else raw_id
    entry = WALKIE_CLIPS.get(clip_id)
    if not entry or (time.time() - entry[0]) > WALKIE_CLIP_TTL_SEC:
        return web.Response(status=404, text="walkie clip expired", headers=_cors_headers())
    mp3_bytes = entry[1]
    return web.Response(
        body=mp3_bytes,
        status=200,
        headers={
            **_cors_headers(),
            "Content-Type": "audio/mpeg",
            "Content-Length": str(len(mp3_bytes)),
            "Cache-Control": "no-store",
        },
    )


async def handle_walkie_inbox_push(request: web.Request) -> web.Response:
    key = _check_remote_key(request)
    if not key:
        return web.json_response({"ok": False, "error": "invalid_key"}, status=403, headers=_cors_headers())
    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad_json"}, status=400, headers=_cors_headers())

    b64 = str(payload.get("audio_b64", "")).strip()
    text = str(payload.get("text", "Lời nhắn thoại từ bé ở nhà")).strip()[:220]
    sender = str(payload.get("sender", "Bé ở nhà")).strip()[:36] or "Bé ở nhà"
    try:
        raw_audio = base64.b64decode(b64) if b64 else b""
    except Exception:
        return web.json_response({"ok": False, "error": "bad_base64"}, status=400, headers=_cors_headers())

    mp3_bytes = await asyncio.to_thread(_transcode_to_walkie_mp3, raw_audio)
    if not mp3_bytes:
        return web.json_response({"ok": False, "error": "transcode_failed"}, status=422, headers=_cors_headers())

    clip_id = _store_walkie_clip(mp3_bytes)
    item = {
        "id": clip_id,
        "ts": int(time.time()),
        "sender": sender,
        "text": text,
        "clip_path": f"/remote/walkie/clip/{clip_id}.mp3",
        "bytes": len(mp3_bytes),
    }
    box = WALKIE_INBOX.setdefault(key, [])
    box.insert(0, item)
    del box[20:]
    log.info("Walkie inbox PUSHED clip=%s (%d B) from %s: %s", clip_id, len(mp3_bytes), sender, text[:60])
    return web.json_response({"ok": True, "id": clip_id, "count": len(box)}, headers=_cors_headers())


async def handle_walkie_inbox_get(request: web.Request) -> web.Response:
    key = _check_remote_key(request)
    if not key:
        return web.json_response({"ok": False, "error": "invalid_key"}, status=403, headers=_cors_headers())
    base = _public_base_url(request)
    now = time.time()
    raw_box = WALKIE_INBOX.get(key, [])
    live_msgs: list[dict[str, Any]] = []
    for item in raw_box:
        cid = item.get("id", "")
        clip = WALKIE_CLIPS.get(cid)
        if clip and (now - clip[0]) <= WALKIE_CLIP_TTL_SEC:
            live_msgs.append({**item, "clip_url": f"{base}{item['clip_path']}"})
    WALKIE_INBOX[key] = [m for m in raw_box if m.get("id") in {x["id"] for x in live_msgs}]
    return web.json_response({"ok": True, "count": len(live_msgs), "messages": live_msgs}, headers=_cors_headers())


async def handle_remote_ai_voice(request: web.Request) -> web.Response:
    key = _check_remote_key(request)
    if not key:
        return web.json_response({"ok": False, "error": "invalid_key"}, status=403, headers=_cors_headers())
    if EMBEDDED_BRAIN is None or not _embedded_brain_ready():
        return web.json_response({"ok": False, "error": "cloud_brain_offline"}, status=503, headers=_cors_headers())

    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad_json"}, status=400, headers=_cors_headers())

    b64 = str(payload.get("audio_b64", "")).strip()
    if "," in b64 and b64.startswith("data:"):
        b64 = b64.split(",", 1)[1]
    play_on_otto = bool(payload.get("play_on_otto", True))
    try:
        raw_audio = base64.b64decode(b64) if b64 else b""
    except Exception:
        return web.json_response({"ok": False, "error": "bad_base64"}, status=400, headers=_cors_headers())
    if len(raw_audio) < 64:
        return web.json_response({"ok": False, "error": "empty_audio"}, status=400, headers=_cors_headers())

    wav_8k = await asyncio.to_thread(_transcode_to_wav_8k, raw_audio)
    if not wav_8k:
        return web.json_response({"ok": False, "error": "transcode_failed"}, status=422, headers=_cors_headers())

    http_sess = request.app.get(EMBEDDED_BRAIN.HTTP_SESSION_KEY)
    if http_sess is None:
        return web.json_response({"ok": False, "error": "brain_session_unavailable"}, status=503, headers=_cors_headers())

    ai_res = await EMBEDDED_BRAIN.process_remote_audio_turn(http_sess, wav_8k)
    if not ai_res.get("ok"):
        return web.json_response(
            {"ok": False, "error": ai_res.get("error", "no_speech"), "reply_text": ""},
            status=200,
            headers=_cors_headers(),
        )

    pcm24 = ai_res.get("pcm24", b"")
    mp3_bytes = await asyncio.to_thread(_pcm24k_to_walkie_mp3, pcm24) if pcm24 else None
    clip_id = ""
    reply_clip_url = ""
    if mp3_bytes:
        clip_id = _store_walkie_clip(mp3_bytes)
        reply_clip_url = f"{_public_base_url(request)}/remote/walkie/clip/{clip_id}.mp3"

    delivered = False
    music_cmd = str(ai_res.get("music", "") or "")
    act_cmd = str(ai_res.get("action", "") or "")
    is_stop_cmd = (music_cmd == "__stop__") or (act_cmd == "stop")
    is_new_song = bool(
        music_cmd
        and music_cmd not in ("__stop__", "__pause__", "__resume__")
        and not music_cmd.startswith("__seek__:")
    )
    has_robot = bool(REMOTE_ROBOTS.get(key) and REMOTE_ROBOTS[key].get("ws") and not REMOTE_ROBOTS[key]["ws"].closed)
    if has_robot:
        if is_stop_cmd:
            await _send_robot_ws_fire(key, "/api/action", {"action": "stop"})
            delivered = await _send_robot_ws_fire(key, "/api/music", {"action": "stop"})
            await _send_robot_ws_fire(key, "/api/soul", {"display_mode": 0})
            await _send_robot_ws_fire(key, "/api/emotion", {"emotion": "neutral"})
        else:
            await _send_robot_ws_fire(key, "/api/emotion", {"emotion": ai_res.get("emotion", "happy")})
            await EMBEDDED_BRAIN.trigger_robot_studio(
                http_sess,
                "",
                act_cmd,
                music_cmd,
                int(ai_res.get("volume", -1)),
                int(ai_res.get("volume_delta", 0)),
                ai_res.get("auto_dance", ""),
                ai_res.get("alarm", ""),
                ai_res.get("alarm_tone", ""),
                action_dir=int(ai_res.get("action_dir", 1)),
                steps=int(ai_res.get("steps", 0)),
                brightness=int(ai_res.get("brightness", -1)),
                brightness_delta=int(ai_res.get("brightness_delta", 0)),
                hud=str(ai_res.get("hud", "") or ""),
                pomo=str(ai_res.get("pomo", "") or ""),
                sleep=str(ai_res.get("sleep", "") or ""),
            )
            if play_on_otto and reply_clip_url and not is_new_song:
                delivered = await _send_robot_ws_fire(key, "/api/music", {"action": "play", "song": reply_clip_url})
            else:
                delivered = True

    return web.json_response(
        {
            "ok": True,
            "said": ai_res.get("said", ""),
            "reply_text": ai_res.get("reply_text", ""),
            "emotion": "neutral" if is_stop_cmd else ai_res.get("emotion", "happy"),
            "action": "stop" if is_stop_cmd else act_cmd,
            "action_dir": ai_res.get("action_dir", 1),
            "music": "__stop__" if is_stop_cmd else music_cmd,
            "hud": ai_res.get("hud", ""),
            "pomo": ai_res.get("pomo", ""),
            "go_home": is_stop_cmd,
            "voice": ai_res.get("voice", ""),
            "voice_style": ai_res.get("voice_style", "natural"),
            "engine_used": ai_res.get("engine_used", ""),
            "bot_name": ai_res.get("bot_name", "Otto"),
            "owner_name": ai_res.get("owner_name", "anh Phong"),
            "delivered": delivered,
            "reply_clip_url": reply_clip_url,
            "bytes": len(mp3_bytes) if mp3_bytes else 0,
            "latency_sec": ai_res.get("latency_sec", 0.0),
        },
        headers=_cors_headers(),
    )


async def handle_walkie_clear(request: web.Request) -> web.Response:
    key = _check_remote_key(request)
    if not key:
        return web.json_response({"ok": False, "error": "invalid_key"}, status=403, headers=_cors_headers())
    WALKIE_INBOX.pop(key, None)
    return web.json_response({"ok": True, "count": 0}, headers=_cors_headers())


def create_app() -> web.Application:
    app = web.Application(client_max_size=4 * 1024 * 1024)
    app.on_startup.append(_prewarm_popular_songs)
    app.on_shutdown.append(_on_shutdown)
    app.on_cleanup.append(_on_cleanup)
    app.router.add_get("/", handle_health)
    app.router.add_get("/health", handle_health)
    app.router.add_route("OPTIONS", "/health", handle_remote_options)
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
    app.router.add_get("/remote/lock", handle_remote_lock_get)
    app.router.add_post("/remote/lock", handle_remote_lock_post)
    app.router.add_post("/remote/pc_ping", handle_remote_pc_ping)
    app.router.add_get("/remote/brain/ws", handle_remote_brain_ws)
    app.router.add_get("/remote/brain/voices", handle_remote_brain_voices)
    app.router.add_post("/remote/brain/voice", handle_remote_brain_voice)
    app.router.add_get("/remote/brain/identity", handle_remote_brain_identity_get)
    app.router.add_post("/remote/brain/identity", handle_remote_brain_identity_post)
    app.router.add_post("/remote/walkie/send", handle_walkie_send)
    app.router.add_get("/remote/walkie/clip/{clip_id}", handle_walkie_clip)
    app.router.add_post("/remote/walkie/inbox_push", handle_walkie_inbox_push)
    app.router.add_get("/remote/walkie/inbox", handle_walkie_inbox_get)
    app.router.add_post("/remote/walkie/clear", handle_walkie_clear)
    app.router.add_post("/remote/ai_voice", handle_remote_ai_voice)
    app.router.add_route("OPTIONS", "/remote/status", handle_remote_options)
    app.router.add_route("OPTIONS", "/remote/cmd", handle_remote_options)
    app.router.add_route("OPTIONS", "/remote/lock", handle_remote_options)
    app.router.add_route("OPTIONS", "/remote/pc_ping", handle_remote_options)
    app.router.add_route("OPTIONS", "/remote/brain/voices", handle_remote_options)
    app.router.add_route("OPTIONS", "/remote/brain/voice", handle_remote_options)
    app.router.add_route("OPTIONS", "/remote/brain/identity", handle_remote_options)
    app.router.add_route("OPTIONS", "/remote/walkie/send", handle_remote_options)
    app.router.add_route("OPTIONS", "/remote/walkie/inbox_push", handle_remote_options)
    app.router.add_route("OPTIONS", "/remote/walkie/inbox", handle_remote_options)
    app.router.add_route("OPTIONS", "/remote/walkie/clear", handle_remote_options)
    app.router.add_route("OPTIONS", "/remote/ai_voice", handle_remote_options)

    brain_mod = _init_embedded_brain()
    if brain_mod is not None:
        app.on_startup.append(brain_mod.on_startup)
        app.on_cleanup.append(brain_mod.on_cleanup)
        app.router.add_get("/ota/", brain_mod.handle_ota)
        app.router.add_post("/ota/", brain_mod.handle_ota)
        app.router.add_get("/ota", brain_mod.handle_ota)
        app.router.add_post("/ota", brain_mod.handle_ota)
        app.router.add_get("/xiaozhi/v1/", brain_mod.handle_ws)
        app.router.add_get("/xiaozhi/v1", brain_mod.handle_ws)
        app.router.add_get("/voices", brain_mod.handle_voices_get)
        app.router.add_post("/voice", brain_mod.handle_voice_post)
        app.router.add_get("/identity", brain_mod.handle_identity_get)
        app.router.add_post("/identity", brain_mod.handle_identity_post)
        app.router.add_get("/knowledge", brain_mod.handle_knowledge_get)
        app.router.add_post("/knowledge", brain_mod.handle_knowledge_post)
        app.router.add_post("/mode", brain_mod.handle_brain_mode_post)
        app.router.add_get("/owner_sample.wav", brain_mod.handle_owner_sample_get)
        app.router.add_get("/remote/brain/knowledge", brain_mod.handle_knowledge_get)
        app.router.add_post("/remote/brain/knowledge", brain_mod.handle_knowledge_post)
        app.router.add_post("/remote/brain/mode", brain_mod.handle_brain_mode_post)
        app.router.add_get("/remote/brain/owner_sample.wav", brain_mod.handle_owner_sample_get)
        app.router.add_route("OPTIONS", "/voices", handle_remote_options)
        app.router.add_route("OPTIONS", "/voice", handle_remote_options)
        app.router.add_route("OPTIONS", "/identity", handle_remote_options)
        app.router.add_route("OPTIONS", "/knowledge", handle_remote_options)
        app.router.add_route("OPTIONS", "/mode", handle_remote_options)
        app.router.add_route("OPTIONS", "/remote/brain/knowledge", handle_remote_options)
        app.router.add_route("OPTIONS", "/remote/brain/mode", handle_remote_options)
    return app


def main() -> None:
    log.info("Starting Otto Multi-Source Music Server on http://%s:%d (ffmpeg=%s)", HOST, PORT, FFMPEG_BIN)
    web.run_app(create_app(), host=HOST, port=PORT, print=None)


if __name__ == "__main__":
    main()
