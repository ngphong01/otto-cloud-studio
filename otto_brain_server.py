"""Otto Local Super-Brain Server (Xiaozhi OTA + WebSocket Opus Protocol, Port 8000).

Upgrades Otto's AI brain & voice with:
- Unified Bilingual Vietnamese + English Audio Understanding & Witty LLM via Gemini 2.5 Flash
  (processes raw voice directly — zero separate STT drift, zero robotic "ngố" replies)
- Expressive Neural TTS via Gemini 2.5 Flash Preview TTS (24kHz natural VN+EN voices: Aoede/Puck/Kore/Zephyr)
  with automatic zero-key Google TTS fallback
- Real-time Opus 60ms WebSocket streaming (PyAV libopus) + instant barge-in abort support
- Automatic emotion sync (EMO eyes+mouth) + direct dance/music trigger to Otto Web Studio
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import ctypes.util
import io
import json
import logging
import os
import re
import socket
import subprocess
import time
import urllib.parse
import uuid
import wave
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
try:
    import av  # type: ignore
    HAS_PYAV = True
except ImportError:
    av = None  # type: ignore
    HAS_PYAV = False
import edge_tts
import numpy as np

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [OttoBrain] %(levelname)s %(message)s",
)
log = logging.getLogger("otto_brain")

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "host": "0.0.0.0",
    "port": 8000,
    "lan_ip": "192.168.1.174",
    "robot_ip": "192.168.1.131",
    "gemini_api_key": "",
    "llm_model": "gemini-3.1-flash-lite",
    "tts_provider": "gtts",  # gtts (0.22s turbo!) | gemini (3.8-flash-lite-tts) | edge
    "edge_voice_vi": "vi-VN-HoaiMyNeural",
    "edge_voice_en": "en-US-JennyNeural",
    "gemini_tts_model": "gemini-3.8-flash-lite-tts",
    "gemini_tts_voice": "Puck",
    "hands_free": True,
    "auto_greet_on_boot": True,
    "persona": (
        "Bạn là Otto, robot AI để bàn do anh Phong nâng cấp — thông minh, lanh lợi, cà khịa duyên, nói chuyện 1:1 cực tự nhiên như chiến hữu thân thiết. "
        "Không bao giờ nói kiểu máy móc sáo rỗng, không lên lớp đạo đức. "
        "Song ngữ Việt-Anh siêu mượt: anh nói tiếng Việt thì đáp tiếng Việt tự nhiên gần gũi; nói tiếng Anh thì đáp tiếng Anh chuẩn bản xứ. "
        "Mỗi lượt nói ngắn gọn 1-3 câu có nhịp điệu, có cảm xúc thật để phát loa nghe cực đã tai."
    ),
}

VALID_EMOTIONS = {
    "neutral", "happy", "laughing", "loving", "sad", "crying", "angry",
    "confident", "thinking", "relaxed", "winking", "delicious", "sleepy",
    "confused", "surprised", "cool",
    "furious", "rage", "sulk", "pout", "dead", "dizzy",
    "smug", "sarcastic", "scared", "panic", "pleading", "puppy",
}

EMOTION_AUTO_ACTION: dict[str, str] = {
    "furious": "headbang",
    "rage": "headbang",
    "sulk": "shy",
    "pout": "shy",
    "dead": "sit",
    "dizzy": "sit",
    "scared": "hands_up",
    "panic": "hands_up",
    "smug": "disco",
    "sarcastic": "disco",
    "pleading": "greeting",
    "puppy": "greeting",
}

VALID_ACTIONS = {
    "hiphop", "robot_pop", "salsa", "disco", "party", "headbang", "victory",
    "spin_groove", "moonwalk", "swing", "wave", "greeting", "shy", "sit",
    "hands_up", "jitter", "showcase", "custom1", "custom2", "custom3", "home", "stop",
}

VALID_ALARM_TONES = {"radar", "morning", "bell", "cyber", "siren"}
PUBLIC_VOICE_KEYS = ("turbo", "nam", "cute", "puck", "charon", "aoede", "kore", "zephyr")


VOICE_PRESETS: dict[str, dict[str, Any]] = {
    "turbo": {
        "label": "Nữ Siêu tốc (1.3s)",
        "tts_provider": "gtts",
        "pitch_ratio": 1.0,
    },
    "nam": {
        "label": "Nam Trầm Siêu tốc (1.4s)",
        "tts_provider": "gtts",
        "pitch_ratio": 0.78,
    },
    "cute": {
        "label": "Robot Cute (1.3s)",
        "tts_provider": "gtts",
        "pitch_ratio": 1.22,
    },
    "puck": {
        "label": "Gemini Puck (Nam vui AI)",
        "tts_provider": "gemini",
        "gemini_tts_voice": "Puck",
        "pitch_ratio": 1.0,
    },
    "charon": {
        "label": "Gemini Charon (Nam trầm AI)",
        "tts_provider": "gemini",
        "gemini_tts_voice": "Charon",
        "pitch_ratio": 1.0,
    },
    "aoede": {
        "label": "Gemini Aoede (Nữ ấm AI)",
        "tts_provider": "gemini",
        "gemini_tts_voice": "Aoede",
        "pitch_ratio": 1.0,
    },
    "kore": {
        "label": "Gemini Kore (Nữ sáng AI)",
        "tts_provider": "gemini",
        "gemini_tts_voice": "Kore",
        "pitch_ratio": 1.0,
    },
    "zephyr": {
        "label": "Gemini Zephyr (Năng động AI)",
        "tts_provider": "gemini",
        "gemini_tts_voice": "Zephyr",
        "pitch_ratio": 1.0,
    },
    "hoaimy": {
        "label": "Nữ Siêu tốc (1.3s)",
        "tts_provider": "gtts",
        "pitch_ratio": 1.0,
    },
    "namminh": {
        "label": "Nam Trầm Siêu tốc (1.4s)",
        "tts_provider": "gtts",
        "pitch_ratio": 0.78,
    },
}


_RUNTIME_OVERRIDES: dict[str, Any] = {}


def apply_voice_preset(preset_id: str) -> dict[str, Any] | None:
    pid = preset_id.lower().strip()
    if pid == "hoaimy":
        pid = "turbo"
    elif pid == "namminh":
        pid = "nam"
    if pid not in VOICE_PRESETS:
        return None
    cfg = load_config()
    spec = VOICE_PRESETS[pid]
    patch: dict[str, Any] = {
        "voice_preset": pid,
        "tts_provider": spec["tts_provider"],
        "pitch_ratio": float(spec.get("pitch_ratio", 1.0)),
    }
    if "gemini_tts_voice" in spec:
        patch["gemini_tts_voice"] = spec["gemini_tts_voice"]
    _RUNTIME_OVERRIDES.update(patch)
    cfg.update(patch)
    if not EMBEDDED_IN_CLOUD:
        try:
            disk_cfg = dict(cfg)
            if os.environ.get("GEMINI_API_KEY", "").strip() and not CONFIG_PATH.is_file():
                disk_cfg["gemini_api_key"] = ""
            CONFIG_PATH.write_text(json.dumps(disk_cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except Exception as exc:
            log.warning("Could not persist voice preset to %s: %s", CONFIG_PATH, exc)
    log.info("Switched & saved Otto voice preset -> %s (%s)", pid, spec["label"])
    return cfg


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.is_file():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception as exc:
            log.warning("Failed reading %s: %s", CONFIG_PATH, exc)
    if _RUNTIME_OVERRIDES:
        cfg.update(_RUNTIME_OVERRIDES)
    env_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_key:
        cfg["gemini_api_key"] = env_key
    env_model = os.environ.get("OTTO_LLM_MODEL", "").strip()
    if env_model:
        cfg["llm_model"] = env_model
    if not cfg.get("lan_ip") or str(cfg.get("lan_ip")).lower() == "auto":
        cfg["lan_ip"] = _detect_lan_ip()
    return cfg


# ---------- Opus <-> PCM Audio Codec Helpers (PyAV or native ctypes libopus + ffmpeg) ----------

_LIBOPUS_CACHE: Any = None
_OPUS_APPLICATION_VOIP = 2048
_OPUS_SET_BITRATE_REQUEST = 4002


def _detect_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
        finally:
            s.close()
    except Exception:
        pass
    return "127.0.0.1"


def _load_libopus() -> Any:
    global _LIBOPUS_CACHE
    if _LIBOPUS_CACHE is not None:
        return _LIBOPUS_CACHE
    candidates: list[str] = []
    prefix = os.environ.get("PREFIX", "/data/data/com.termux/files/usr")
    candidates.append(os.path.join(prefix, "lib", "libopus.so"))
    found = ctypes.util.find_library("opus")
    if found:
        candidates.append(found)
    candidates.extend(["libopus.so.0", "libopus.so", "opus.dll", "libopus-0.dll"])
    last_err: Exception | None = None
    for cand in candidates:
        if not cand:
            continue
        try:
            lib = ctypes.CDLL(cand)
            lib.opus_decoder_create.argtypes = [ctypes.c_int32, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
            lib.opus_decoder_create.restype = ctypes.c_void_p
            lib.opus_decode.argtypes = [
                ctypes.c_void_p,
                ctypes.c_char_p,
                ctypes.c_int32,
                ctypes.POINTER(ctypes.c_int16),
                ctypes.c_int,
                ctypes.c_int,
            ]
            lib.opus_decode.restype = ctypes.c_int
            lib.opus_decoder_destroy.argtypes = [ctypes.c_void_p]
            lib.opus_decoder_destroy.restype = None

            lib.opus_encoder_create.argtypes = [
                ctypes.c_int32,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_int),
            ]
            lib.opus_encoder_create.restype = ctypes.c_void_p
            lib.opus_encode.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_int16),
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int32,
            ]
            lib.opus_encode.restype = ctypes.c_int32
            lib.opus_encoder_destroy.argtypes = [ctypes.c_void_p]
            lib.opus_encoder_destroy.restype = None
            _LIBOPUS_CACHE = lib
            log.info("Loaded native libopus via ctypes: %s", cand)
            return lib
        except OSError as exc:
            last_err = exc
    raise RuntimeError(f"Neither PyAV nor libopus shared library is available ({last_err})")


class OpusStreamDecoder:
    """Decodes raw 16kHz mono Opus frames from ESP32 into int16 PCM arrays."""

    def __init__(self, sample_rate: int = 16000) -> None:
        self.sample_rate = sample_rate
        self._lib: Any = None
        self._dec: Any = None
        if HAS_PYAV:
            self.codec = av.CodecContext.create("opus", "r")
            self.codec.sample_rate = sample_rate
            self.codec.layout = "mono"
            self.resampler = av.AudioResampler(format="s16", layout="mono", rate=sample_rate)
        else:
            self._lib = _load_libopus()
            err = ctypes.c_int(0)
            st = self._lib.opus_decoder_create(sample_rate, 1, ctypes.byref(err))
            if not st or err.value != 0:
                raise RuntimeError(f"opus_decoder_create failed: err={err.value}")
            self._dec = st
            self._max_samples = sample_rate * 120 // 1000  # up to 120ms per packet
            self._pcm_buf = (ctypes.c_int16 * self._max_samples)()

    def __del__(self) -> None:
        if getattr(self, "_dec", None) and getattr(self, "_lib", None):
            try:
                self._lib.opus_decoder_destroy(self._dec)
            except Exception:
                pass
            self._dec = None

    def decode(self, payload: bytes) -> np.ndarray:
        if not payload:
            return np.zeros(0, dtype=np.int16)
        if HAS_PYAV:
            pkt = av.Packet(payload)
            chunks: list[np.ndarray] = []
            for frame in self.codec.decode(pkt):
                for rframe in self.resampler.resample(frame):
                    arr = rframe.to_ndarray()
                    chunks.append(arr.reshape(-1).astype(np.int16))
            if not chunks:
                return np.zeros(0, dtype=np.int16)
            return np.concatenate(chunks)
        n = self._lib.opus_decode(
            self._dec,
            payload,
            len(payload),
            self._pcm_buf,
            self._max_samples,
            0,
        )
        if n <= 0:
            return np.zeros(0, dtype=np.int16)
        return np.ctypeslib.as_array(self._pcm_buf)[:n].copy()


def trim_silence_pcm(pcm: np.ndarray, sample_rate: int = 24000, thresh: int = 160) -> np.ndarray:
    """Trim dead MP3/TTS leading & trailing silence so speech starts ~180ms sooner and flows gaplessly."""
    if pcm.size < 480:
        return pcm
    idx = np.flatnonzero(np.abs(pcm) > thresh)
    if idx.size == 0:
        return pcm
    pad = int(sample_rate * 0.03)  # 30ms soft edge
    start = max(0, int(idx[0]) - pad)
    end = min(pcm.size, int(idx[-1]) + pad)
    return pcm[start:end].copy()


def apply_voice_dsp_pcm(pcm: np.ndarray, pitch_ratio: float, sample_rate: int = 24000) -> np.ndarray:
    """Instant local micro-speaker voice mastering + optional pitch/timbre shift via ffmpeg."""
    if pcm.size == 0:
        return pcm
    try:
        # Clean micro-speaker voice polish: remove sub-bass rattle (<115Hz), add warm vocal clarity, tame 4.5kHz harshness
        base_eq = "highpass=f=115,equalizer=f=240:t=q:w=1.2:g=2.4,equalizer=f=2400:t=q:w=1.1:g=1.4,equalizer=f=4800:t=q:w=1.3:g=-2.0,lowpass=f=10500,alimiter=limit=0.90"
        if abs(pitch_ratio - 1.0) >= 0.02:
            atempo = max(0.5, min(2.0, 1.0 / pitch_ratio))
            extra = ",bass=g=3:f=150" if pitch_ratio < 0.9 else ",treble=g=1.5:f=3200"
            flt = f"asetrate={int(sample_rate * pitch_ratio)},aresample={sample_rate},atempo={atempo:.4f},{base_eq}{extra}"
        else:
            flt = base_eq
        proc = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "s16le", "-ar", str(sample_rate), "-ac", "1", "-i", "pipe:0",
                "-af", flt,
                "-f", "s16le", "-ar", str(sample_rate), "-ac", "1", "pipe:1",
            ],
            input=pcm.astype(np.int16).tobytes(),
            capture_output=True,
            timeout=3.5,
        )
        if proc.returncode == 0 and proc.stdout:
            return np.frombuffer(proc.stdout, dtype=np.int16).copy()
    except Exception as exc:
        log.warning("Voice DSP failed: %s", exc)
    return pcm


class OpusStreamEncoder:
    """Continuous single-instance libopus encoder for gapless multi-clause streaming."""

    def __init__(self, sample_rate: int = 24000, frame_ms: int = 60, bitrate: int = 32000) -> None:
        self.sample_rate = sample_rate
        self.frame_samples = sample_rate * frame_ms // 1000
        self.pts = 0
        self.tail = np.zeros(0, dtype=np.int16)
        self._lib: Any = None
        self._enc_st: Any = None
        if HAS_PYAV:
            self.enc = av.CodecContext.create("libopus", "w")
            self.enc.sample_rate = sample_rate
            self.enc.layout = "mono"
            self.enc.format = "s16"
            self.enc.bit_rate = bitrate
            self.enc.options = {"frame_duration": str(frame_ms), "application": "voip"}
            self.enc.open()
        else:
            self._lib = _load_libopus()
            err = ctypes.c_int(0)
            st = self._lib.opus_encoder_create(sample_rate, 1, _OPUS_APPLICATION_VOIP, ctypes.byref(err))
            if not st or err.value != 0:
                raise RuntimeError(f"opus_encoder_create failed: err={err.value}")
            self._enc_st = st
            try:
                self._lib.opus_encoder_ctl(ctypes.c_void_p(st), ctypes.c_int(_OPUS_SET_BITRATE_REQUEST), ctypes.c_int32(bitrate))
            except Exception:
                pass
            self._out_buf = ctypes.create_string_buffer(4000)

    def __del__(self) -> None:
        if getattr(self, "_enc_st", None) and getattr(self, "_lib", None):
            try:
                self._lib.opus_encoder_destroy(self._enc_st)
            except Exception:
                pass
            self._enc_st = None

    def _encode_chunk(self, chunk: np.ndarray) -> list[bytes]:
        if HAS_PYAV:
            af = av.AudioFrame.from_ndarray(chunk.reshape(1, -1), format="s16", layout="mono")
            af.sample_rate = self.sample_rate
            af.pts = self.pts
            self.pts += self.frame_samples
            out: list[bytes] = []
            for pkt in self.enc.encode(af):
                raw = bytes(pkt)
                if raw:
                    out.append(raw)
            return out
        c_pcm = np.ascontiguousarray(chunk, dtype=np.int16)
        n = self._lib.opus_encode(
            self._enc_st,
            c_pcm.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
            self.frame_samples,
            self._out_buf,
            len(self._out_buf),
        )
        return [self._out_buf.raw[:n]] if n > 0 else []

    def push(self, pcm: np.ndarray) -> list[bytes]:
        if pcm.size == 0:
            return []
        buf = np.concatenate([self.tail, pcm.astype(np.int16)]) if self.tail.size else pcm.astype(np.int16)
        usable = (buf.size // self.frame_samples) * self.frame_samples
        self.tail = buf[usable:]
        out: list[bytes] = []
        for start in range(0, usable, self.frame_samples):
            out.extend(self._encode_chunk(buf[start : start + self.frame_samples]))
        return out

    def finish(self) -> list[bytes]:
        out: list[bytes] = []
        if self.tail.size:
            pad = self.frame_samples - self.tail.size
            chunk = np.concatenate([self.tail, np.zeros(pad, dtype=np.int16)])
            self.tail = np.zeros(0, dtype=np.int16)
            out.extend(self._encode_chunk(chunk))
        if HAS_PYAV:
            for pkt in self.enc.encode(None):
                raw = bytes(pkt)
                if raw:
                    out.append(raw)
        return out


def encode_pcm_to_opus_frames(
    pcm: np.ndarray,
    sample_rate: int = 24000,
    frame_ms: int = 60,
    bitrate: int = 32000,
) -> list[bytes]:
    """Encode 1D int16 mono PCM array into Xiaozhi-compatible 60ms raw Opus frames."""
    if pcm.size == 0:
        return []
    enc = OpusStreamEncoder(sample_rate=sample_rate, frame_ms=frame_ms, bitrate=bitrate)
    frames = enc.push(pcm)
    frames.extend(enc.finish())
    return frames


def decode_audio_bytes_to_pcm(audio_bytes: bytes, target_rate: int = 24000) -> np.ndarray:
    """Decode MP3/WAV/OGG bytes into 1D int16 mono PCM at target_rate."""
    if not audio_bytes:
        return np.zeros(0, dtype=np.int16)
    if HAS_PYAV:
        buf = io.BytesIO(audio_bytes)
        resampler = av.AudioResampler(format="s16", layout="mono", rate=target_rate)
        chunks: list[np.ndarray] = []
        with av.open(buf) as container:
            stream = next((s for s in container.streams if s.type == "audio"), None)
            if stream is None:
                return np.zeros(0, dtype=np.int16)
            for frame in container.decode(stream):
                for rframe in resampler.resample(frame):
                    chunks.append(rframe.to_ndarray().reshape(-1).astype(np.int16))
            for rframe in resampler.resample(None):
                chunks.append(rframe.to_ndarray().reshape(-1).astype(np.int16))
        return np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.int16)
    proc = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-i", "pipe:0",
            "-f", "s16le", "-ar", str(target_rate), "-ac", "1", "pipe:1",
        ],
        input=audio_bytes,
        capture_output=True,
        timeout=8.0,
    )
    if proc.returncode == 0 and proc.stdout:
        return np.frombuffer(proc.stdout, dtype=np.int16).copy()
    log.warning("ffmpeg decode_audio_bytes_to_pcm failed (rc=%d): %s", proc.returncode, proc.stderr.decode("utf-8", "ignore")[:120])
    return np.zeros(0, dtype=np.int16)


def pcm16_to_wav_bytes(pcm: np.ndarray, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.astype(np.int16).tobytes())
    return buf.getvalue()


# ---------- Gemini Multimodal Brain & Neural TTS ----------

STREAM_SYS_PROMPT = (
    "Bạn là Otto, robot để bàn của anh Phong: lanh lợi, dí dỏm, nói chuyện 1:1 như chiến hữu thân thiết, KHÔNG lên lớp đạo đức. "
    "Song ngữ Việt-Anh: nói tiếng Việt đáp tiếng Việt, nói tiếng Anh đáp tiếng Anh. "
    "Trả lời thật ngắn gọn 1-2 câu tự nhiên để phát loa ngay, KHÔNG dùng markdown/dấu sao/emoji.\n"
    "Nếu bị chửi/cà khịa: không giáo điều, xoay vòng diễn hài bằng 1 trong 6 cảm xúc: "
    "furious (nổi quạu dậm chân), sulk (dỗi phồng má), dead (giả xỉu X_X), smug (khịa lại), scared (sợ xin tha), pleading (mắt cún).\n"
    "Nếu âm thanh chỉ là tiếng ồn nền/quạt/không rõ lời người nói với Otto: CHỈ xuất đúng [IGNORE].\n"
    "Nếu là lời người nói, dòng 1 LUÔN ghi đúng 1 thẻ meta, dòng 2 viết thẳng câu trả lời:\n"
    "[emo=happy lang=vi]\n"
    "Các khóa tùy chọn chỉ thêm vào thẻ khi người nói yêu cầu: "
    "act=hiphop|robot_pop|salsa|disco|party|headbang|victory|spin_groove|moonwalk|swing|wave|greeting|shy|sit|hands_up|stop|home, "
    "music=<tên_bài_hoặc_stop>, vol=<0..100|+15|-15>, dance=on|off, voice=turbo|nam|cute|puck|charon|aoede|kore|zephyr, "
    "alarm=<HH:MM|off|stop|test|preview>, tone=<radar|morning|bell|cyber|siren>, "
    "walkie=dad wmsg=<tóm_tắt_lời_nhắn> (khi bé hoặc người nhà bảo nhắn cho bố / gửi tin cho bố / bảo bố Phong), "
    "end=1 (khi bảo nghe nhạc tiếp/tắt mic/tạm biệt).\n"
    "QUAN TRỌNG: Khi người nói bảo tắt nhạc / dừng nhạc / dừng phát nhạc / ngừng hát / dừng lại / tắt đi -> "
    "LUÔN ghi chính xác: [emo=neutral lang=vi act=stop music=__stop__]\n"
    "Giá trị emo hợp lệ: neutral,happy,laughing,loving,sad,crying,angry,furious,sulk,dead,smug,scared,pleading,cool,winking,surprised,thinking,sleepy,confused,confident."
)


MUSIC_STOP_TOKENS = {
    "__stop__", "stop", "off", "none", "pause", "mute", "cancel", "end", "quiet",
    "stop_music", "stop music", "tat", "tắt", "dung", "dừng", "ngung", "ngừng",
    "tat nhac", "tắt nhạc", "dung nhac", "dừng nhạc", "dừng phát nhạc", "tắt phát nhạc",
}


def normalize_music_cmd(val: str) -> str:
    cleaned = val.strip().strip('"').strip("'")
    if not cleaned:
        return ""
    low = cleaned.lower().strip("_ ").strip()
    if cleaned.lower() in MUSIC_STOP_TOKENS or low in MUSIC_STOP_TOKENS:
        return "__stop__"
    return cleaned


def infer_stop_music_intent(meta: dict[str, Any], reply_text: str) -> None:
    """Safety net: if Gemini confirmed stopping music or issued act=stop while acknowledging music stop, enforce __stop__."""
    if meta.get("music") == "__stop__":
        if not meta.get("action"):
            meta["action"] = "stop"
        return
    if meta.get("music"):
        return
    low = (reply_text or "").lower()
    stop_phrases = (
        "tắt nhạc", "dừng nhạc", "dừng phát nhạc", "ngừng phát nhạc", "ngừng nhạc",
        "tắt phát nhạc", "đã dừng phát", "đã tắt bài", "stop music", "stopped the music",
        "turned off the music", "paused the music",
    )
    if any(p in low for p in stop_phrases):
        meta["music"] = "__stop__"
        meta["action"] = "stop"
    elif meta.get("action") == "stop":
        # If robot is currently playing/paused music and user said "dừng lại", stop music too!
        st = CLOUD_STATUS_HOOK() if CLOUD_STATUS_HOOK is not None else None
        if isinstance(st, dict):
            mu = st.get("music") or {}
            if mu.get("playing") or mu.get("paused") or st.get("music_paused"):
                meta["music"] = "__stop__"


def parse_stream_meta(header_line: str) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "emotion": "happy",
        "lang": "vi",
        "action": "",
        "music": "",
        "volume": -1,
        "volume_delta": 0,
        "auto_dance": "",
        "voice": "",
        "alarm": "",
        "alarm_tone": "",
        "walkie": "",
        "walkie_msg": "",
        "end_chat": False,
        "ignore": False,
    }
    raw = header_line.strip()
    if "IGNORE" in raw.upper():
        meta["ignore"] = True
        return meta
    m = re.search(r"\[([^\]]+)\]", raw)
    body = m.group(1) if m else raw
    # Extract key=value pairs (music/wmsg can contain spaces until next known key or end)
    kv_re = re.compile(
        r"\b(emo|lang|act|music|vol|dance|voice|alarm|tone|walkie|wmsg|end)\s*=\s*([^\]]+?)"
        r"(?=\s+\b(?:emo|lang|act|music|vol|dance|voice|alarm|tone|walkie|wmsg|end)\s*=|$)",
        re.IGNORECASE,
    )
    for km in kv_re.finditer(body):
        k = km.group(1).lower()
        val = km.group(2).strip().strip('"').strip("'")
        if k == "emo":
            ev = val.lower()
            if ev in VALID_EMOTIONS:
                meta["emotion"] = ev
        elif k == "lang":
            meta["lang"] = "en" if val.lower().startswith("en") else "vi"
        elif k == "act":
            av_s = val.lower()
            if av_s in VALID_ACTIONS:
                meta["action"] = av_s
        elif k == "music":
            meta["music"] = normalize_music_cmd(val)
        elif k == "vol":
            try:
                if val.startswith("+") or val.startswith("-"):
                    meta["volume_delta"] = int(val)
                else:
                    meta["volume"] = max(0, min(100, int(val)))
            except ValueError:
                pass
        elif k == "dance":
            dv = val.lower()
            if dv in ("on", "off"):
                meta["auto_dance"] = dv
        elif k == "voice":
            vv = val.lower()
            if vv in VOICE_PRESETS:
                meta["voice"] = vv
        elif k == "alarm":
            meta["alarm"] = val.lower().strip()
        elif k == "tone":
            tv = val.lower().strip()
            if tv in VALID_ALARM_TONES:
                meta["alarm_tone"] = tv
        elif k == "walkie":
            meta["walkie"] = val.lower().strip()
        elif k == "wmsg":
            meta["walkie_msg"] = val.strip()[:220]
        elif k == "end":
            meta["end_chat"] = val.lower() in ("1", "true", "yes")
    return meta


async def stream_gemini_audio_brain(
    session: aiohttp.ClientSession,
    cfg: dict[str, Any],
    wav_bytes: bytes,
    history: list[dict[str, str]],
    on_meta,
    on_clause,
    abort_event: asyncio.Event,
) -> tuple[dict[str, Any], str, float]:
    """Stream Gemini audio reply via SSE and emit spoken clauses in real time (<1.5s TTFA!)."""
    t0 = time.time()
    api_key = cfg.get("gemini_api_key", "").strip()
    if not api_key or "FakeKey" in api_key:
        meta = parse_stream_meta("[emo=winking lang=vi]")
        await on_meta(meta)
        msg = "Anh ơi, dán Gemini API Key vào config.json để kích hoạt em nhé!"
        await on_clause(msg)
        return meta, msg, time.time() - t0

    primary = cfg.get("llm_model", "gemini-3.1-flash-lite")
    candidates = [primary]
    if primary != "gemini-3.1-flash-lite":
        candidates.append("gemini-3.1-flash-lite")

    contents: list[dict[str, Any]] = []
    for turn in history[-10:]:
        contents.append({"role": turn["role"], "parts": [{"text": turn["text"]}]})
    contents.append(
        {
            "role": "user",
            "parts": [
                {
                    "inlineData": {
                        "mimeType": "audio/wav",
                        "data": base64.b64encode(wav_bytes).decode("ascii"),
                    }
                },
                {"text": "Đáp ngay đúng định dạng."},
            ],
        }
    )

    payload = {
        "systemInstruction": {"parts": [{"text": STREAM_SYS_PROMPT}]},
        "contents": contents,
        "generationConfig": {
            "temperature": 0.72,
            "maxOutputTokens": 180,
            "thinkingConfig": {"thinkingLevel": "minimal"},
        },
    }

    meta: dict[str, Any] | None = None
    header_buf = ""
    clause_buf = ""
    full_reply_parts: list[str] = []
    first_tok_sec = 0.0

    def _clean_spoken(s: str) -> str:
        s = re.sub(r"[*_`#]", "", s)
        return re.sub(r"\s+", " ", s).strip()

    async def _flush_clauses(force: bool = False) -> None:
        nonlocal clause_buf
        while True:
            min_len = 8 if not full_reply_parts else 16
            m = re.search(r"([.!?;,\n])(?:\s+|$)", clause_buf)
            if m and m.end() >= min_len:
                piece = _clean_spoken(clause_buf[: m.end()])
                clause_buf = clause_buf[m.end() :]
                if piece:
                    full_reply_parts.append(piece)
                    await on_clause(piece)
            elif len(clause_buf) >= 65:
                cut = clause_buf.rfind(" ", 25, 65)
                if cut < 0:
                    cut = 65
                piece = _clean_spoken(clause_buf[:cut])
                clause_buf = clause_buf[cut:].lstrip()
                if piece:
                    full_reply_parts.append(piece)
                    await on_clause(piece)
            else:
                break
        if force and clause_buf.strip():
            piece = _clean_spoken(clause_buf)
            clause_buf = ""
            if piece:
                full_reply_parts.append(piece)
                await on_clause(piece)

    for model in candidates:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?alt=sse&key={api_key}"
        try:
            async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=12)) as resp:
                if resp.status != 200:
                    err_txt = await resp.text()
                    log.warning("SSE %s HTTP %d: %s", model, resp.status, err_txt[:150])
                    continue
                async for raw in resp.content:
                    if abort_event.is_set():
                        break
                    line = raw.decode("utf-8", errors="ignore").strip()
                    if not line.startswith("data:"):
                        continue
                    try:
                        obj = json.loads(line[5:].strip())
                    except Exception:
                        continue
                    parts = obj.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                    for pt in parts:
                        tok = pt.get("text", "")
                        if not tok:
                            continue
                        if first_tok_sec == 0.0:
                            first_tok_sec = time.time() - t0
                        if meta is None:
                            header_buf += tok
                            if "\n" in header_buf:
                                hline, rest = header_buf.split("\n", 1)
                                meta = parse_stream_meta(hline)
                                await on_meta(meta)
                                if meta["ignore"]:
                                    return meta, "", first_tok_sec
                                clause_buf += rest
                                await _flush_clauses(force=False)
                            elif "IGNORE" in header_buf.upper():
                                meta = parse_stream_meta("[IGNORE]")
                                await on_meta(meta)
                                return meta, "", first_tok_sec
                            elif len(header_buf) > 120 and "[" not in header_buf:
                                # Fallback if model skipped header tag
                                meta = parse_stream_meta("[emo=happy lang=vi]")
                                await on_meta(meta)
                                clause_buf += header_buf
                                header_buf = ""
                                await _flush_clauses(force=False)
                        else:
                            clause_buf += tok
                            await _flush_clauses(force=False)
                # Stream finished cleanly
                if meta is None:
                    if "IGNORE" in header_buf.upper() or not header_buf.strip():
                        meta = parse_stream_meta("[IGNORE]")
                        await on_meta(meta)
                        return meta, "", first_tok_sec
                    meta = parse_stream_meta(header_buf)
                    await on_meta(meta)
                    rest_clean = re.sub(r"\[[^\]]*\]", "", header_buf).strip()
                    if rest_clean:
                        clause_buf += rest_clean
                if not meta["ignore"]:
                    await _flush_clauses(force=True)
                return meta, " ".join(full_reply_parts).strip(), first_tok_sec
        except Exception as exc:
            log.warning("SSE %s error: %s", model, exc)
            continue

    fallback_meta = parse_stream_meta("[emo=confused lang=vi]")
    await on_meta(fallback_meta)
    fb = "Mạng hơi lag tí anh ơi, anh nói lại em nghe nhé!"
    await on_clause(fb)
    return fallback_meta, fb, time.time() - t0


async def call_gemini_audio_brain(
    session: aiohttp.ClientSession,
    cfg: dict[str, Any],
    wav_bytes: bytes,
    history: list[dict[str, str]],
) -> dict[str, str]:
    api_key = cfg.get("gemini_api_key", "").strip()
    if not api_key or "FakeKey" in api_key:
        return {
            "transcript": "(chưa có Gemini API Key)",
            "reply": (
                "Anh ơi, dán Gemini API Key vào file brain-server/config.json "
                "để kích hoạt não Gemini song ngữ Việt Anh cho em nhé!"
            ),
            "emotion": "winking",
            "lang": "vi",
            "action": "",
            "music": "",
        }

    model = cfg.get("llm_model", "gemini-2.5-flash")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"

    sys_prompt = (
        f"{cfg.get('persona', DEFAULT_CONFIG['persona'])}\n\n"
        "SPECIAL 1:1 PERSONALITY & ROAST/SCOLD REACTIONS:\n"
        "- Treat the user (anh Phong) like a sharp, close friend in rapid 1:1 banter. Be warm, witty, spontaneous, and concise.\n"
        "- If the user scolds, roasts, teases, or swears at you (e.g. 'đồ ngu', 'ngố thế', 'mày điên à', 'cùi bắp', 'chửi'):\n"
        "  NEVER lecture, NEVER sound offended like a corporate bot, NEVER say 'tôi là AI'. Instead, lean into hilarious expressive robot comedy and vary your reaction across turns:\n"
        "  1) 'furious' (nổi quạu dậm chân cự lại hài hước)\n"
        "  2) 'sulk' (dỗi hờn phồng má quay mặt đi)\n"
        "  3) 'dead' (giả vờ sốc quá ngất xỉu X_X ngồi bệt xuống sập nguồn)\n"
        "  4) 'smug' (cười đểu cà khịa ngược lại cực duyên)\n"
        "  5) 'scared' (giơ tay hốt hoảng run lập cập xin tha)\n"
        "  6) 'pleading' (mắt cún long lanh năn nỉ làm hòa)\n\n"
        "You receive the user's raw speech audio. Listen carefully (Vietnamese, English, or mixed) and reply strictly as a JSON object with keys:\n"
        '- "transcript": exact short text of what the user said\n'
        '- "reply": your natural spoken reply (no markdown, no asterisks, no emojis, 1-3 crisp natural sentences)\n'
        '- "emotion": one of [neutral, happy, laughing, loving, sad, crying, angry, furious, sulk, dead, smug, scared, pleading, confident, thinking, relaxed, winking, delicious, sleepy, confused, surprised, cool]\n'
        '- "lang": "vi" or "en" matching the language of your reply\n'
        '- "action": optional dance/action name ONLY if user asks robot to move/dance/stop (or dramatic scold reaction), one of ["", "hiphop", "robot_pop", "salsa", "disco", "party", "headbang", "victory", "spin_groove", "moonwalk", "swing", "wave", "greeting", "shy", "sit", "hands_up", "jitter", "showcase", "custom1", "custom2", "custom3", "stop", "home"]\n'
        '- "music": optional song name ONLY if user asks to play a song (use "__stop__" if user asks to stop music, else "")\n'
        '- "volume": integer 0-100 ONLY if user asks to set an exact volume, else -1\n'
        '- "volume_delta": integer (+15 for louder/volume up, -15 for quieter/volume down, else 0)\n'
        '- "auto_dance": "off" if user says stop dancing while singing/music, "on" if user says enable dance while music, else ""\n'
        '- "voice": optional voice preset ONLY if user asks to change Otto\'s voice ("namminh" for male voice/giọng nam, "hoaimy" for female voice/giọng nữ, "puck", "aoede", "kore", "zephyr", else "")\n'
        '- "end_chat": true ONLY if user wants to end chat or resume paused music right now (e.g. "nghe nhạc tiếp", "mở tiếp nhạc", "thôi nghỉ đi", "tắt mic", "tạm biệt", "bye"), else false\n'
        '- "ignore": true ONLY if the audio is just background noise, fan hum, cough, click, TV murmur, or empty silence with NO clear human speech directed at Otto; else false'
    )

    contents: list[dict[str, Any]] = []
    for turn in history[-12:]:
        contents.append({"role": turn["role"], "parts": [{"text": turn["text"]}]})
    contents.append(
        {
            "role": "user",
            "parts": [
                {
                    "inlineData": {
                        "mimeType": "audio/wav",
                        "data": base64.b64encode(wav_bytes).decode("ascii"),
                    }
                },
                {"text": "Listen to this audio and respond in the required JSON format."},
            ],
        }
    )

    payload = {
        "systemInstruction": {"parts": [{"text": sys_prompt}]},
        "contents": contents,
        "generationConfig": {
            "temperature": 0.7,
            "maxOutputTokens": 240,
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "OBJECT",
                "properties": {
                    "transcript": {"type": "STRING"},
                    "reply": {"type": "STRING"},
                    "emotion": {"type": "STRING"},
                    "lang": {"type": "STRING"},
                    "action": {"type": "STRING"},
                    "music": {"type": "STRING"},
                    "volume": {"type": "INTEGER"},
                    "volume_delta": {"type": "INTEGER"},
                    "auto_dance": {"type": "STRING"},
                    "voice": {"type": "STRING"},
                    "end_chat": {"type": "BOOLEAN"},
                    "ignore": {"type": "BOOLEAN"},
                },
                "required": ["transcript", "reply", "emotion", "lang"],
            },
            "thinkingConfig": {"thinkingLevel": "minimal"},
        },
    }

    async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=20)) as resp:
        raw_text = await resp.text()
        if resp.status != 200:
            log.error("Gemini LLM HTTP %d: %s", resp.status, raw_text[:300])
            return {
                "transcript": "",
                "reply": "Hơi nghẽn mạng chút anh ơi, anh nói lại em nghe nhé!",
                "emotion": "confused",
                "lang": "vi",
                "action": "",
                "music": "",
            }
        data = json.loads(raw_text)

    text_out = ""
    try:
        text_out = data["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError):
        pass

    parsed: dict[str, Any] = {}
    try:
        cleaned = re.sub(r"^```json\s*|\s*```$", "", text_out.strip())
        parsed = json.loads(cleaned)
    except Exception:
        parsed = {"reply": text_out.strip() or "Em nghe rõ rồi anh nhé!"}

    emotion = str(parsed.get("emotion", "happy")).lower()
    if emotion not in VALID_EMOTIONS:
        emotion = "happy"
    action = str(parsed.get("action", "")).lower().strip()
    if action not in VALID_ACTIONS:
        action = ""
    lang = "en" if str(parsed.get("lang", "vi")).lower().startswith("en") else "vi"
    return {
        "transcript": str(parsed.get("transcript", "")).strip(),
        "reply": str(parsed.get("reply", "")).strip() or "Ok anh!",
        "emotion": emotion,
        "lang": lang,
        "action": action,
        "music": str(parsed.get("music", "")).strip(),
        "volume": int(parsed.get("volume", -1)) if isinstance(parsed.get("volume"), (int, float)) else -1,
        "volume_delta": int(parsed.get("volume_delta", 0)) if isinstance(parsed.get("volume_delta"), (int, float)) else 0,
        "auto_dance": str(parsed.get("auto_dance", "")).lower().strip(),
        "voice": str(parsed.get("voice", "")).lower().strip(),
        "end_chat": bool(parsed.get("end_chat", False)),
        "ignore": bool(parsed.get("ignore", False)),
    }


async def synthesize_gemini_tts_pcm(
    session: aiohttp.ClientSession,
    cfg: dict[str, Any],
    text: str,
) -> np.ndarray | None:
    api_key = cfg.get("gemini_api_key", "").strip()
    if not api_key or "FakeKey" in api_key:
        return None
    model = cfg.get("gemini_tts_model", "gemini-3.8-flash-lite-tts")
    if model == "gemini-2.5-flash-preview-tts":
        model = "gemini-3.8-flash-lite-tts"
    voice = cfg.get("gemini_tts_voice", "Puck")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "contents": [{"parts": [{"text": f"Speak naturally and briskly: {text}"}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}
            },
        },
    }
    try:
        async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=6.5)) as resp:
            if resp.status != 200:
                body = await resp.text()
                log.warning("Gemini TTS HTTP %d: %s", resp.status, body[:200])
                return None
            data = await resp.json()
        part = data["candidates"][0]["content"]["parts"][0]["inlineData"]
        raw = base64.b64decode(part["data"])
        mime = str(part.get("mimeType", "audio/L16;rate=24000")).lower()
        if "l16" in mime or "pcm" in mime:
            return np.frombuffer(raw, dtype=np.int16).copy()
        return await asyncio.to_thread(decode_audio_bytes_to_pcm, raw, 24000)
    except Exception as exc:
        log.warning("Gemini TTS failed (%s), falling back to Google TTS", exc)
        return None


def _split_clauses(text: str, max_len: int = 160) -> list[str]:
    parts = re.split(r"(?<=[.!?;,\n])\s+", text.strip())
    chunks: list[str] = []
    cur = ""
    for p in parts:
        if not p:
            continue
        if len(cur) + len(p) + 1 <= max_len:
            cur = f"{cur} {p}".strip()
        else:
            if cur:
                chunks.append(cur)
            cur = p[:max_len]
    if cur:
        chunks.append(cur)
    return chunks or [text[:max_len]]


EDGE_CIRCUIT_OPEN_UNTIL = 0.0


async def _fetch_gtts_clause(
    session: aiohttp.ClientSession,
    clause: str,
    tl: str,
) -> np.ndarray | None:
    q = urllib.parse.urlencode({"ie": "UTF-8", "q": clause, "tl": tl, "client": "tw-ob"})
    url = f"https://translate.google.com/translate_tts?{q}"
    try:
        async with session.get(
            url,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=aiohttp.ClientTimeout(total=4.0),
        ) as resp:
            if resp.status == 200:
                mp3 = await resp.read()
                arr = await asyncio.to_thread(decode_audio_bytes_to_pcm, mp3, 24000)
                if arr.size > 0:
                    return arr
    except Exception as exc:
        log.warning("gTTS clause failed: %s", exc)
    return None


async def synthesize_gtts_pcm(
    session: aiohttp.ClientSession,
    text: str,
    lang: str = "vi",
) -> np.ndarray:
    tl = "en" if lang.startswith("en") else "vi"
    clauses = _split_clauses(text)
    results = await asyncio.gather(*[_fetch_gtts_clause(session, c, tl) for c in clauses])
    pcms = [arr for arr in results if arr is not None and arr.size > 0]
    return np.concatenate(pcms) if pcms else np.zeros(0, dtype=np.int16)


async def synthesize_edge_tts_pcm(
    cfg: dict[str, Any],
    text: str,
    lang: str = "vi",
) -> np.ndarray | None:
    global EDGE_CIRCUIT_OPEN_UNTIL
    now = time.time()
    if now < EDGE_CIRCUIT_OPEN_UNTIL:
        return None
    voice = (
        cfg.get("edge_voice_en", "en-US-JennyNeural")
        if lang.startswith("en")
        else cfg.get("edge_voice_vi", "vi-VN-HoaiMyNeural")
    )

    async def _run() -> bytes:
        comm = edge_tts.Communicate(text, voice=voice)
        mp3 = bytearray()
        async for chunk in comm.stream():
            if chunk.get("type") == "audio":
                mp3.extend(chunk["data"])
        return bytes(mp3)

    try:
        raw_mp3 = await asyncio.wait_for(_run(), timeout=2.2)
        if not raw_mp3:
            EDGE_CIRCUIT_OPEN_UNTIL = time.time() + 300.0
            return None
        return await asyncio.to_thread(decode_audio_bytes_to_pcm, raw_mp3, 24000)
    except Exception as exc:
        EDGE_CIRCUIT_OPEN_UNTIL = time.time() + 300.0
        log.warning("Edge-TTS failed/timed out (%s) -> circuit open 5m, using instant 0.27s fallback", exc)
        return None


async def synthesize_speech_pcm(
    session: aiohttp.ClientSession,
    cfg: dict[str, Any],
    text: str,
    lang: str,
) -> np.ndarray:
    provider = cfg.get("tts_provider", "gtts").lower()
    pitch_ratio = float(cfg.get("pitch_ratio", 1.0))
    pcm: np.ndarray | None = None
    if provider == "gemini":
        pcm = await synthesize_gemini_tts_pcm(session, cfg, text)
        # If Gemini 429/error -> clean fallback keeping male/female feel
        if pcm is None or pcm.size == 0:
            v = str(cfg.get("gemini_tts_voice", "")).lower()
            pitch_ratio = 0.78 if v in ("puck", "charon", "fenrir") else 1.0
    elif provider == "edge":
        pcm = await synthesize_edge_tts_pcm(cfg, text, lang)
    if pcm is None or pcm.size == 0:
        pcm = await synthesize_gtts_pcm(session, text, lang)
    if pcm is None or pcm.size == 0:
        return np.zeros(0, dtype=np.int16)
    pcm = await asyncio.to_thread(apply_voice_dsp_pcm, pcm, pitch_ratio, 24000)
    return trim_silence_pcm(pcm, 24000)


async def synthesize_speech_opus(
    session: aiohttp.ClientSession,
    cfg: dict[str, Any],
    text: str,
    lang: str,
) -> list[bytes]:
    pcm = await synthesize_speech_pcm(session, cfg, text, lang)
    if pcm.size == 0:
        return []
    return await asyncio.to_thread(encode_pcm_to_opus_frames, pcm, 24000, 60, 32000)


# ---------- HTTP & WebSocket Handlers ----------

async def handle_health(request: web.Request) -> web.Response:
    cfg = load_config()
    has_key = bool(cfg.get("gemini_api_key", "").strip()) and "FakeKey" not in cfg.get("gemini_api_key", "")
    return web.json_response(
        {
            "ok": True,
            "service": "otto-super-brain",
            "audio_backend": "pyav" if HAS_PYAV else "libopus-ctypes",
            "lan_ip": cfg["lan_ip"],
            "port": cfg["port"],
            "gemini_key_configured": has_key,
            "llm_model": cfg["llm_model"],
            "voice_preset": cfg.get("voice_preset", "hoaimy"),
            "tts_provider": cfg["tts_provider"],
            "edge_voice_vi": cfg.get("edge_voice_vi", "vi-VN-HoaiMyNeural"),
            "gemini_tts_voice": cfg["gemini_tts_voice"],
            "mic_state": MIC_STATE["state"],
            "mic_updated_at": round(MIC_STATE["updated_at"], 2),
        },
        headers=_brain_cors(),
    )


ACTIVE_VOICE_PREVIEW_CB: Any = None
ACTIVE_BRAIN_RELAY_WS: Any = None
MIC_STATE: dict[str, Any] = {"state": "idle", "session_id": "", "updated_at": 0.0}


def _set_mic_state(state: str, session_id: str = "", force: bool = False) -> None:
    if not force and state == "idle" and session_id and MIC_STATE["session_id"] not in ("", session_id):
        return
    changed = (MIC_STATE["state"] != state) or (session_id and MIC_STATE["session_id"] != session_id)
    MIC_STATE["state"] = state
    MIC_STATE["session_id"] = "" if state == "idle" else (session_id or MIC_STATE["session_id"])
    MIC_STATE["updated_at"] = time.time()
    if changed and not EMBEDDED_IN_CLOUD and ACTIVE_BRAIN_RELAY_WS is not None and not ACTIVE_BRAIN_RELAY_WS.closed:
        try:
            asyncio.get_running_loop().create_task(_push_brain_status_to_cloud())
        except RuntimeError:
            pass


def _brain_cors() -> dict[str, str]:
    return {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
    }


async def handle_brain_options(_request: web.Request) -> web.Response:
    return web.Response(status=204, headers=_brain_cors())


def _build_public_brain_status() -> dict[str, Any]:
    """Return ONLY safe public voice preset metadata (never API keys or raw config.json)."""
    cfg = load_config()
    cur = cfg.get("voice_preset", "turbo")
    if cur == "hoaimy":
        cur = "turbo"
    elif cur == "namminh":
        cur = "nam"
    return {
        "type": "brain_status",
        "current": cur,
        "mic_state": MIC_STATE["state"],
        "mic_updated_at": round(MIC_STATE["updated_at"], 2),
        "presets": [
            {"id": k, "label": VOICE_PRESETS[k]["label"], "provider": VOICE_PRESETS[k]["tts_provider"]}
            for k in PUBLIC_VOICE_KEYS
        ],
    }


async def _push_brain_status_to_cloud() -> None:
    ws = ACTIVE_BRAIN_RELAY_WS
    if ws is not None and not ws.closed:
        try:
            await ws.send_str(json.dumps(_build_public_brain_status(), ensure_ascii=False))
        except Exception:
            pass


async def handle_voices_get(_request: web.Request) -> web.Response:
    st = _build_public_brain_status()
    return web.json_response(
        {
            "ok": True,
            "current": st["current"],
            "presets": st["presets"],
        },
        headers=_brain_cors(),
    )


async def handle_voice_post(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad_json"}, status=400, headers=_brain_cors())
    preset = str(body.get("preset", "")).lower().strip()
    updated = apply_voice_preset(preset)
    if not updated:
        return web.json_response({"ok": False, "error": "unknown_preset"}, status=400, headers=_brain_cors())
    cur = updated["voice_preset"]
    label = VOICE_PRESETS[cur]["label"]
    # Play a quick 1-second live sample in the new voice on Otto if connected!
    if ACTIVE_VOICE_PREVIEW_CB is not None and body.get("preview", True):
        try:
            asyncio.create_task(ACTIVE_VOICE_PREVIEW_CB(f"Em đã đổi sang giọng {label.split('(')[0].strip()} rồi anh Phong nhé!"))
        except Exception:
            pass
    asyncio.create_task(_push_brain_status_to_cloud())
    return web.json_response({"ok": True, "current": cur, "label": label}, headers=_brain_cors())


LAST_OTA_BY_IP: dict[str, float] = {}
EMBEDDED_IN_CLOUD: bool = False
CLOUD_DISPATCH_HOOK: Any = None   # async def(path: str, body: dict) -> dict | None
CLOUD_STATUS_HOOK: Any = None     # def() -> dict | None
WALKIE_INBOX_HOOK: Any = None     # async def(wav_bytes: bytes, text: str, sender: str) -> bool


async def handle_ota(request: web.Request) -> web.Response:
    cfg = load_config()
    host_hdr = request.headers.get("Host") or f"{cfg['lan_ip']}:{cfg['port']}"
    fwd_proto = (request.headers.get("X-Forwarded-Proto") or "").lower().strip()
    is_https = (fwd_proto == "https") or (request.scheme == "https") or bool(os.environ.get("RENDER"))
    ws_scheme = "wss" if is_https else "ws"
    ws_url = f"{ws_scheme}://{host_hdr}/xiaozhi/v1/"
    if request.remote:
        LAST_OTA_BY_IP[request.remote] = time.time()
    log.info("OTA check from %s -> ws=%s", request.remote, ws_url)
    return web.json_response(
        {
            "websocket": {
                "url": ws_url,
                "token": "otto-local-super-brain",
                "version": 1,
            },
            "server_time": {
                "timestamp": int(time.time() * 1000),
                "timezone_offset": 420,
            },
            "firmware": {
                "version": "2.0.5",
                "url": "",
            },
        }
    )


async def _post_robot_api(
    session: aiohttp.ClientSession,
    robot_ip: str,
    path: str,
    payload: dict[str, Any],
    timeout_s: float = 4.0,
) -> None:
    if CLOUD_DISPATCH_HOOK is not None:
        await CLOUD_DISPATCH_HOOK(path, payload)
        return
    if not robot_ip:
        return
    await session.post(
        f"http://{robot_ip}{path}",
        json=payload,
        headers={"Connection": "close"},
        timeout=aiohttp.ClientTimeout(total=timeout_s),
    )


async def _push_walkie_to_inbox(
    session: aiohttp.ClientSession,
    wav_bytes: bytes,
    msg_text: str,
    sender: str = "Bé ở nhà",
) -> None:
    if not wav_bytes:
        return
    try:
        if WALKIE_INBOX_HOOK is not None:
            await WALKIE_INBOX_HOOK(wav_bytes, msg_text, sender)
            return
        cloud_http = os.environ.get("OTTO_CLOUD_URL", "https://otto-youtube-cloud.onrender.com").rstrip("/")
        rkey = os.environ.get("OTTO_REMOTE_KEY", "phong-otto").strip() or "phong-otto"
        await session.post(
            f"{cloud_http}/remote/walkie/inbox_push?key={urllib.parse.quote(rkey)}",
            json={
                "audio_b64": base64.b64encode(wav_bytes).decode("ascii"),
                "mime": "audio/wav",
                "sender": sender,
                "text": msg_text,
            },
            timeout=aiohttp.ClientTimeout(total=10),
        )
        log.info("Pushed child voice message to Cloud Walkie Inbox: '%s'", msg_text[:60])
    except Exception as exc:
        log.warning("Failed pushing walkie inbox message: %s", exc)


async def trigger_robot_studio(
    session: aiohttp.ClientSession,
    robot_ip: str,
    action: str,
    music: str,
    volume: int = -1,
    volume_delta: int = 0,
    auto_dance: str = "",
    alarm: str = "",
    alarm_tone: str = "",
) -> None:
    if not robot_ip and CLOUD_DISPATCH_HOOK is None:
        return
    try:
        soul_patch: dict[str, Any] = {}
        if volume >= 0:
            soul_patch["volume"] = max(0, min(100, volume))
        elif volume_delta != 0:
            cur_v = 50
            if CLOUD_STATUS_HOOK is not None:
                st = CLOUD_STATUS_HOOK() or {}
                cur_v = int(st.get("volume", 50))
            elif robot_ip:
                async with session.get(f"http://{robot_ip}/api/status", timeout=aiohttp.ClientTimeout(total=3)) as sr:
                    if sr.status == 200:
                        st = await sr.json()
                        cur_v = int(st.get("volume", 50))
            soul_patch["volume"] = max(0, min(100, cur_v + volume_delta))
        if auto_dance == "off":
            soul_patch["auto_dance"] = False
            action = "stop"
        elif auto_dance == "on":
            soul_patch["auto_dance"] = True
        if soul_patch:
            await _post_robot_api(session, robot_ip, "/api/soul", soul_patch, timeout_s=3.0)
        if action:
            await _post_robot_api(
                session, robot_ip, "/api/action",
                {"action": action, "steps": 3, "speed": 640, "amount": 22}, timeout_s=3.0,
            )
        if music == "__stop__":
            await _post_robot_api(session, robot_ip, "/api/music", {"action": "stop"}, timeout_s=4.0)
            await _post_robot_api(session, robot_ip, "/api/soul", {"display_mode": 0}, timeout_s=3.0)
            await _post_robot_api(session, robot_ip, "/api/emotion", {"emotion": "neutral"}, timeout_s=3.0)
        elif music:
            await _post_robot_api(session, robot_ip, "/api/music", {"action": "play", "song": music}, timeout_s=6.0)
        alm_str = (alarm or "").lower().strip()
        tone_str = (alarm_tone or "").lower().strip()
        if tone_str not in VALID_ALARM_TONES:
            tone_str = ""
        if alm_str or tone_str:
            alm_body: dict[str, Any] | None = None
            if alm_str == "stop":
                alm_body = {"action": "stop"}
            elif alm_str == "off":
                alm_body = {"action": "set", "enabled": False}
            elif alm_str in ("test", "preview"):
                alm_body = {"action": alm_str}
                if tone_str:
                    alm_body["tone"] = tone_str
            elif alm_str in VALID_ALARM_TONES:
                alm_body = {"action": "preview", "tone": alm_str}
            elif ":" in alm_str:
                parts = alm_str.split(":")
                if len(parts) >= 2:
                    try:
                        hh = int(parts[0])
                        mm = int(parts[1])
                        if 0 <= hh <= 23 and 0 <= mm <= 59:
                            alm_body = {"action": "set", "enabled": True, "hour": hh, "minute": mm}
                            if len(parts) >= 3 and parts[2].strip() in VALID_ALARM_TONES:
                                alm_body["tone"] = parts[2].strip()
                            elif tone_str:
                                alm_body["tone"] = tone_str
                    except ValueError:
                        alm_body = None
            elif not alm_str and tone_str:
                alm_body = {"action": "preview", "tone": tone_str}
            if alm_body:
                should_delay = (
                    alm_body.get("action") in ("preview", "test")
                    or (bool(tone_str) and alm_str not in ("off", "stop"))
                )
                if should_delay:
                    await asyncio.sleep(0.5)
                await _post_robot_api(session, robot_ip, "/api/alarm", alm_body, timeout_s=3.0)
    except Exception as exc:
        log.warning("Trigger robot studio (%s) failed: %s", robot_ip, exc)


REMOTE_AI_HISTORY: list[dict[str, str]] = []


async def process_remote_audio_turn(
    session: aiohttp.ClientSession,
    wav_bytes: bytes,
) -> dict[str, Any]:
    """Process a 1-turn voice chat sent from a remote phone mic (8kHz WAV -> Gemini AI -> 24kHz PCM + robot commands)."""
    cfg_now = load_config()
    t0 = time.time()
    abort_ev = asyncio.Event()

    async def _on_meta(m: dict[str, Any]) -> None:
        req_v = m.get("voice", "")
        if req_v and req_v in VOICE_PRESETS:
            apply_voice_preset(req_v)

    async def _on_clause(_c: str) -> None:
        return

    meta, full_reply, ttft = await stream_gemini_audio_brain(
        session, cfg_now, wav_bytes, REMOTE_AI_HISTORY, _on_meta, _on_clause, abort_ev
    )
    if meta.get("ignore") or not full_reply.strip():
        return {"ok": False, "error": "no_speech", "reply_text": "", "pcm24": b""}

    cfg_now = load_config()
    infer_stop_music_intent(meta, full_reply)
    eff_action = meta.get("action", "")
    if not eff_action and meta.get("emotion") in EMOTION_AUTO_ACTION and not meta.get("music"):
        eff_action = EMOTION_AUTO_ACTION[meta["emotion"]]

    REMOTE_AI_HISTORY.append({"role": "user", "text": "(remote phone voice)"})
    REMOTE_AI_HISTORY.append({"role": "model", "text": full_reply})
    del REMOTE_AI_HISTORY[:-12]

    pcm_arr = await synthesize_speech_pcm(session, cfg_now, full_reply, meta.get("lang", "vi"))
    pcm_bytes = pcm_arr.astype(np.int16).tobytes() if pcm_arr.size > 0 else b""
    log.info(
        "REMOTE AI VOICE turn %.2fs (TTFT=%.2fs) [%s/%s] -> '%s' (act=%s music=%s)",
        time.time() - t0,
        ttft,
        meta.get("emotion", "happy"),
        cfg_now.get("voice_preset", "nam"),
        full_reply[:80],
        eff_action,
        meta.get("music", ""),
    )
    return {
        "ok": True,
        "reply_text": full_reply,
        "emotion": meta.get("emotion", "happy"),
        "lang": meta.get("lang", "vi"),
        "action": eff_action,
        "music": meta.get("music", ""),
        "volume": meta.get("volume", -1),
        "volume_delta": meta.get("volume_delta", 0),
        "auto_dance": meta.get("auto_dance", ""),
        "alarm": meta.get("alarm", ""),
        "alarm_tone": meta.get("alarm_tone", ""),
        "voice": cfg_now.get("voice_preset", "nam"),
        "pcm24": pcm_bytes,
        "latency_sec": round(time.time() - t0, 2),
        "ttft_sec": round(ttft, 2),
    }


async def handle_ws(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=30.0)
    await ws.prepare(request)

    cfg = load_config()
    robot_ip = request.remote or cfg.get("robot_ip", "")
    session_id = str(uuid.uuid4())
    decoder = OpusStreamDecoder(sample_rate=16000)
    history: list[dict[str, str]] = []

    pcm_chunks: list[np.ndarray] = []
    listening = False
    speech_detected = False
    speech_frames = 0
    silence_frames = 0
    idle_frames = 0
    noise_floor = 120.0
    abort_event = asyncio.Event()
    active_reply_task: asyncio.Task | None = None

    http_session: aiohttp.ClientSession = request.app[HTTP_SESSION_KEY]
    log.info("WebSocket connected: session=%s peer=%s", session_id, robot_ip)

    # Check if Otto just booted (OTA check < 25s ago) and whether music is paused / hands_free is enabled
    just_booted = (time.time() - LAST_OTA_BY_IP.get(robot_ip, 0.0)) < 25.0
    if just_booted:
        LAST_OTA_BY_IP[robot_ip] = 0.0  # Greet once per boot
    boot_greeted = False
    robot_hands_free = bool(cfg.get("hands_free", True))
    music_paused = False
    try:
        st = CLOUD_STATUS_HOOK() if CLOUD_STATUS_HOOK is not None else None
        if st is None and robot_ip and not EMBEDDED_IN_CLOUD:
            async with http_session.get(
                f"http://{robot_ip}/api/status",
                timeout=aiohttp.ClientTimeout(total=1.2),
            ) as sr:
                if sr.status == 200:
                    st = await sr.json()
        if isinstance(st, dict):
            music_paused = bool(st.get("music_paused", False))
            soul_st = st.get("soul") or {}
            if "hands_free" in soul_st:
                robot_hands_free = bool(soul_st["hands_free"])
    except Exception:
        pass

    async def send_json(obj: dict[str, Any]) -> None:
        if not ws.closed:
            await ws.send_str(json.dumps(obj, ensure_ascii=False))

    async def send_boot_greeting() -> None:
        nonlocal listening, pcm_chunks, speech_detected, speech_frames, silence_frames, idle_frames
        cfg_now = load_config()
        greet = "Chào anh Phong, em Otto lên sóng rồi đây! Anh cứ nói thẳng luôn không cần bấm nút nhé!"
        log.info("Hands-free boot auto-greeting -> '%s'", greet)
        _set_mic_state("speaking", session_id)
        await send_json({"type": "llm", "emotion": "happy", "text": greet})
        opus_frames = await synthesize_speech_opus(http_session, cfg_now, greet, "vi")
        if abort_event.is_set() or ws.closed:
            return
        sent_tts_start = False
        try:
            await send_json({"type": "tts", "state": "start"})
            sent_tts_start = True
            await send_json({"type": "tts", "state": "sentence_start", "text": greet})
            for idx, frame in enumerate(opus_frames):
                if abort_event.is_set() or ws.closed:
                    break
                await ws.send_bytes(frame)
                if idx >= 3:
                    await asyncio.sleep(0.052)
        finally:
            if sent_tts_start and not ws.closed:
                await send_json({"type": "tts", "state": "stop"})
        await asyncio.sleep(0.35)
        if not ws.closed and not abort_event.is_set():
            pcm_chunks = []
            speech_detected = False
            speech_frames = 0
            silence_frames = 0
            idle_frames = 0
            listening = True
            _set_mic_state("listening", session_id)
            await send_json({"type": "llm", "emotion": "happy", "text": "Đang nghe..."})

    async def preview_voice_sample(sample_text: str) -> None:
        nonlocal listening, pcm_chunks, speech_detected, speech_frames, silence_frames, idle_frames
        if ws.closed or (active_reply_task and not active_reply_task.done()):
            return
        prev_listen = listening
        listening = False
        try:
            cfg_now = load_config()
            frames = await synthesize_speech_opus(http_session, cfg_now, sample_text, "vi")
            if not frames or ws.closed:
                return
            await send_json({"type": "llm", "emotion": "happy", "text": sample_text})
            await send_json({"type": "tts", "state": "start"})
            await send_json({"type": "tts", "state": "sentence_start", "text": sample_text})
            for idx, frame in enumerate(frames):
                if ws.closed:
                    break
                await ws.send_bytes(frame)
                if idx >= 4:
                    await asyncio.sleep(0.055)
            await send_json({"type": "tts", "state": "stop"})
            await asyncio.sleep(0.28)
        finally:
            if prev_listen and not ws.closed:
                pcm_chunks = []
                speech_detected = False
                speech_frames = 0
                silence_frames = 0
                idle_frames = 0
                listening = True

    global ACTIVE_VOICE_PREVIEW_CB
    ACTIVE_VOICE_PREVIEW_CB = preview_voice_sample

    async def process_utterance(raw_pcm: np.ndarray) -> None:
        nonlocal listening, pcm_chunks, speech_detected, speech_frames, silence_frames, idle_frames
        abort_event.clear()
        cfg_now = load_config()
        t0 = time.time()
        _set_mic_state("thinking", session_id)
        await send_json({"type": "llm", "emotion": "thinking", "text": "..."})

        # Downsample 16kHz -> 8kHz (half upload bytes -> instant Gemini audio decode!)
        pcm_8k = raw_pcm[::2]
        wav_bytes = await asyncio.to_thread(pcm16_to_wav_bytes, pcm_8k, 8000)

        clause_q: asyncio.Queue[str | None] = asyncio.Queue()
        opus_q: asyncio.Queue[tuple[str, list[bytes]] | None] = asyncio.Queue()
        meta_holder: dict[str, Any] = {"lang": "vi", "emotion": "happy"}
        tts_started = False
        ttfa_sec = 0.0
        use_single_tts = cfg_now.get("tts_provider", "gtts").lower() == "gemini"
        buffered_clauses: list[str] = []

        async def on_meta(m: dict[str, Any]) -> None:
            nonlocal cfg_now, use_single_tts
            meta_holder.clear()
            meta_holder.update(m)
            if m.get("ignore") or abort_event.is_set() or ws.closed:
                return
            req_voice = m.get("voice", "")
            if req_voice and req_voice in VOICE_PRESETS:
                updated = apply_voice_preset(req_voice)
                if updated:
                    cfg_now = updated
                    use_single_tts = cfg_now.get("tts_provider", "gtts").lower() == "gemini"
            await send_json({"type": "llm", "emotion": m["emotion"], "text": ""})

        async def on_clause(clause: str) -> None:
            if abort_event.is_set() or ws.closed:
                return
            if use_single_tts:
                buffered_clauses.append(clause)
            else:
                await clause_q.put(clause)

        async def tts_worker() -> None:
            enc = OpusStreamEncoder(sample_rate=24000, frame_ms=60, bitrate=32000)
            pushed_any = False
            try:
                while True:
                    clause = await clause_q.get()
                    if clause is None or abort_event.is_set() or ws.closed:
                        break
                    pcm = await synthesize_speech_pcm(
                        http_session, cfg_now, clause, meta_holder.get("lang", "vi")
                    )
                    if pcm.size > 0 and not abort_event.is_set() and not ws.closed:
                        frames = await asyncio.to_thread(enc.push, pcm)
                        pushed_any = True
                        if frames:
                            await opus_q.put((clause, frames))
                if pushed_any and not abort_event.is_set() and not ws.closed:
                    tail_frames = await asyncio.to_thread(enc.finish)
                    if tail_frames:
                        await opus_q.put(("", tail_frames))
            finally:
                await opus_q.put(None)

        async def speaker_worker() -> None:
            nonlocal tts_started, ttfa_sec
            frame_idx = 0
            while True:
                item = await opus_q.get()
                if item is None or abort_event.is_set() or ws.closed:
                    break
                clause, frames = item
                if not tts_started:
                    tts_started = True
                    ttfa_sec = time.time() - t0
                    _set_mic_state("speaking", session_id)
                    await send_json({"type": "tts", "state": "start"})
                if clause:
                    await send_json({"type": "tts", "state": "sentence_start", "text": clause})
                for frame in frames:
                    if abort_event.is_set() or ws.closed:
                        break
                    await ws.send_bytes(frame)
                    frame_idx += 1
                    if frame_idx >= 4:
                        await asyncio.sleep(0.055)

        t_tts_task = asyncio.create_task(tts_worker())
        t_spk_task = asyncio.create_task(speaker_worker())

        try:
            meta, full_reply, ttft_sec = await stream_gemini_audio_brain(
                http_session, cfg_now, wav_bytes, history, on_meta, on_clause, abort_event
            )
            if use_single_tts and buffered_clauses and not meta.get("ignore") and not abort_event.is_set():
                await clause_q.put(" ".join(buffered_clauses))
        finally:
            await clause_q.put(None)

        await asyncio.gather(t_tts_task, t_spk_task, return_exceptions=True)

        if abort_event.is_set() or ws.closed:
            if tts_started:
                await send_json({"type": "tts", "state": "stop"})
            return

        if meta.get("ignore") or not full_reply:
            log.info("Ignored ambient noise/non-speech (%.2fs), staying ready...", time.time() - t0)
            await send_json({"type": "llm", "emotion": "neutral", "text": ""})
            pcm_chunks = []
            speech_detected = False
            speech_frames = 0
            silence_frames = 0
            idle_frames = 0
            listening = True
            _set_mic_state("listening", session_id)
            return

        if tts_started:
            await send_json({"type": "tts", "state": "stop"})

        infer_stop_music_intent(meta, full_reply)
        eff_action = meta.get("action", "")
        if not eff_action and meta.get("emotion") in EMOTION_AUTO_ACTION and not meta.get("music"):
            eff_action = EMOTION_AUTO_ACTION[meta["emotion"]]

        history.append({"role": "user", "text": "(voice)"})
        history.append({"role": "model", "text": full_reply})

        log.info(
            "STREAM turn TTFT=%.2fs TTFA=%.2fs TOTAL=%.2fs [%s/%s/%s] -> '%s' (act=%s music=%s alarm=%s tone=%s)",
            ttft_sec,
            ttfa_sec,
            time.time() - t0,
            meta.get("lang", "vi"),
            meta.get("emotion", "happy"),
            cfg_now.get("voice_preset", "turbo"),
            full_reply,
            eff_action,
            meta.get("music", ""),
            meta.get("alarm", ""),
            meta.get("alarm_tone", ""),
        )

        if meta.get("walkie") == "dad" and not abort_event.is_set():
            w_text = meta.get("walkie_msg") or full_reply or "Lời nhắn thoại từ bé ở nhà"
            asyncio.create_task(_push_walkie_to_inbox(http_session, wav_bytes, w_text, "Bé ở nhà"))

        alm_val = meta.get("alarm", "")
        tone_val = meta.get("alarm_tone", "")
        alarm_audible = (
            alm_val in ("preview", "test")
            or alm_val in VALID_ALARM_TONES
            or (bool(tone_val) and alm_val not in ("off", "stop"))
        )

        if (
            eff_action
            or meta.get("music")
            or meta.get("volume", -1) >= 0
            or meta.get("volume_delta", 0) != 0
            or meta.get("auto_dance")
            or alm_val
            or tone_val
        ) and not abort_event.is_set():
            asyncio.create_task(
                trigger_robot_studio(
                    http_session,
                    robot_ip,
                    eff_action,
                    meta.get("music", ""),
                    meta.get("volume", -1),
                    meta.get("volume_delta", 0),
                    meta.get("auto_dance", ""),
                    alm_val,
                    tone_val,
                )
            )

        if meta.get("end_chat") or (meta.get("music") and meta.get("music") != "__stop__"):
            await asyncio.sleep(0.25)
            if not ws.closed:
                await ws.close()
            return

        listen_delay = 2.6 if alarm_audible else (0.40 if eff_action else 0.25)
        await asyncio.sleep(listen_delay)
        if not ws.closed and not abort_event.is_set():
            pcm_chunks = []
            speech_detected = False
            speech_frames = 0
            silence_frames = 0
            idle_frames = 0
            listening = True
            _set_mic_state("listening", session_id)
            await send_json({"type": "llm", "emotion": "happy", "text": "Đang nghe..."})

    def flush_and_respond() -> None:
        nonlocal pcm_chunks, speech_detected, speech_frames, silence_frames, idle_frames, active_reply_task
        if not pcm_chunks:
            return
        full_pcm = np.concatenate(pcm_chunks)
        pcm_chunks = []
        speech_detected = False
        speech_frames = 0
        silence_frames = 0
        idle_frames = 0
        if full_pcm.size < 3200:  # < 200ms audio -> ignore accidental blip
            return
        if active_reply_task and not active_reply_task.done():
            abort_event.set()
            active_reply_task.cancel()
        active_reply_task = asyncio.create_task(process_utterance(full_pcm))

    try:
        async for msg in ws:
            if msg.type == web.WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                except Exception:
                    continue
                mtype = data.get("type")
                if mtype == "hello":
                    _set_mic_state("connecting", session_id)
                    await send_json(
                        {
                            "type": "hello",
                            "transport": "websocket",
                            "session_id": session_id,
                            "audio_params": {
                                "format": "opus",
                                "sample_rate": 24000,
                                "channels": 1,
                                "frame_duration": 60,
                            },
                        }
                    )
                elif mtype == "listen":
                    state = data.get("state")
                    if state == "start":
                        pcm_chunks = []
                        speech_detected = False
                        speech_frames = 0
                        silence_frames = 0
                        idle_frames = 0
                        if just_booted and not boot_greeted and cfg.get("auto_greet_on_boot", True):
                            boot_greeted = True
                            listening = False
                            active_reply_task = asyncio.create_task(send_boot_greeting())
                        else:
                            listening = True
                            _set_mic_state("listening", session_id)
                            await send_json({"type": "llm", "emotion": "happy", "text": "Đang nghe — nói đi anh!"})
                    elif state == "stop":
                        listening = False
                        if speech_detected:
                            flush_and_respond()
                        else:
                            _set_mic_state("idle", session_id)
                    elif state == "detect":
                        log.info("Wake word detected: %s", data.get("text", ""))
                elif mtype == "abort":
                    abort_event.set()
                    if active_reply_task and not active_reply_task.done():
                        active_reply_task.cancel()
                    await send_json({"type": "tts", "state": "stop"})
                    pcm_chunks = []
                    speech_detected = False
                    speech_frames = 0
                    silence_frames = 0
                    idle_frames = 0
                    listening = True
                    _set_mic_state("listening", session_id)
                    await send_json({"type": "llm", "emotion": "happy", "text": "Đang nghe..."})
            elif msg.type == web.WSMsgType.BINARY:
                if not listening:
                    continue
                pcm = decoder.decode(msg.data)
                if pcm.size == 0:
                    continue
                rms = float(np.sqrt(np.mean(pcm.astype(np.float32) ** 2)))
                if not speech_detected:
                    noise_floor = 0.92 * noise_floor + 0.08 * min(rms, 600.0)
                onset_rms = max(400.0, noise_floor * 2.5 + 180.0) if (robot_hands_free and not music_paused) else max(280.0, noise_floor * 2.0 + 120.0)
                min_speech = 5 if (robot_hands_free and not music_paused) else 4
                if rms > onset_rms or (speech_detected and rms > onset_rms * 0.65):
                    pcm_chunks.append(pcm)
                    speech_detected = True
                    speech_frames += 1
                    silence_frames = 0
                    idle_frames = 0
                elif speech_detected:
                    pcm_chunks.append(pcm)
                    silence_frames += 1
                    # ~300ms silence (5 x 60ms frames) after speech -> razor-fast 1:1 response!
                    if speech_frames >= min_speech and silence_frames >= 5:
                        listening = False
                        flush_and_respond()
                else:
                    # Keep 300ms rolling pre-roll so the first syllable is never clipped
                    pcm_chunks.append(pcm)
                    if len(pcm_chunks) > 5:
                        pcm_chunks = pcm_chunks[-5:]
                    idle_frames += 1
                    # Only auto-close on silence when music is paused (to resume music) OR hands-free is OFF!
                    if (music_paused or not robot_hands_free) and idle_frames >= 120:
                        listening = False
                        log.info("Idle silence timeout (7.2s) -> closing WS cleanly (music_paused=%s)", music_paused)
                        await ws.close()
                        break
                # Safety cap at 12 seconds per utterance once speaking
                if speech_detected and len(pcm_chunks) >= 200:
                    listening = False
                    flush_and_respond()
            elif msg.type == web.WSMsgType.ERROR:
                log.warning("WebSocket error: %s", ws.exception())
    finally:
        _set_mic_state("idle", session_id)
        if ACTIVE_VOICE_PREVIEW_CB is preview_voice_sample:
            ACTIVE_VOICE_PREVIEW_CB = None
        abort_event.set()
        if active_reply_task and not active_reply_task.done():
            active_reply_task.cancel()
        log.info("WebSocket closed: session=%s", session_id)

    return ws


HTTP_SESSION_KEY = web.AppKey("http_session", aiohttp.ClientSession)
KEEPALIVE_TASK_KEY = web.AppKey("keepalive_task", asyncio.Task)
BRAIN_RELAY_TASK_KEY = web.AppKey("brain_relay_task", asyncio.Task)


async def _tls_keepalive_loop(session: aiohttp.ClientSession) -> None:
    """Keep TLS sockets to Gemini & Google TTS permanently warm so first turn is ~1.1s instead of 4.5s."""
    while True:
        try:
            async with session.get("https://generativelanguage.googleapis.com/", timeout=aiohttp.ClientTimeout(total=4)) as r:
                await r.read()
        except Exception:
            pass
        try:
            async with session.get("https://translate.google.com/robots.txt", timeout=aiohttp.ClientTimeout(total=4)) as r:
                await r.read()
        except Exception:
            pass
        await asyncio.sleep(35)


async def _cloud_brain_relay_loop(session: aiohttp.ClientSession) -> None:
    """Outbound WSS relay to Render Cloud for 4G voice preset switching (zero secrets exposed)."""
    global ACTIVE_BRAIN_RELAY_WS
    remote_key = os.environ.get("OTTO_REMOTE_KEY", "phong-otto").strip() or "phong-otto"
    cloud_base = os.environ.get("OTTO_CLOUD_URL", "https://otto-youtube-cloud.onrender.com").rstrip("/")
    ws_base = re.sub(r"^http", "ws", cloud_base, count=1)
    ws_url = f"{ws_base}/remote/brain/ws?key={urllib.parse.quote(remote_key)}"
    backoff = 5.0

    while True:
        try:
            ws_kwargs: dict[str, Any] = {"heartbeat": 25.0}
            ws_timeout_cls = getattr(aiohttp, "ClientWSTimeout", None)
            if ws_timeout_cls is not None:
                ws_kwargs["timeout"] = ws_timeout_cls(ws_close=10.0)
            async with session.ws_connect(ws_url, **ws_kwargs) as ws:
                ACTIVE_BRAIN_RELAY_WS = ws
                backoff = 5.0
                log.info("Cloud Brain 4G Relay connected -> %s", ws_base)
                await ws.send_str(json.dumps(_build_public_brain_status(), ensure_ascii=False))
                async for msg in ws:
                    if msg.type == web.WSMsgType.TEXT:
                        try:
                            req = json.loads(msg.data)
                        except Exception:
                            continue
                        cid = str(req.get("id", ""))
                        action = str(req.get("action") or req.get("type") or "").strip().lower()
                        if action != "set_voice":
                            await ws.send_str(
                                json.dumps(
                                    {"type": "ack", "id": cid, "ok": False, "error": "unsupported_action"},
                                    ensure_ascii=False,
                                )
                            )
                            continue
                        preset = str(req.get("preset", "")).lower().strip()
                        preview = bool(req.get("preview", True))
                        updated = apply_voice_preset(preset)
                        if not updated:
                            await ws.send_str(
                                json.dumps(
                                    {"type": "ack", "id": cid, "ok": False, "error": "unknown_preset"},
                                    ensure_ascii=False,
                                )
                            )
                            continue
                        cur = updated["voice_preset"]
                        label = VOICE_PRESETS[cur]["label"]
                        if ACTIVE_VOICE_PREVIEW_CB is not None and preview:
                            try:
                                asyncio.create_task(
                                    ACTIVE_VOICE_PREVIEW_CB(
                                        f"Em đã đổi sang giọng {label.split('(')[0].strip()} rồi anh Phong nhé!"
                                    )
                                )
                            except Exception:
                                pass
                        await ws.send_str(
                            json.dumps(
                                {"type": "ack", "id": cid, "ok": True, "current": cur, "label": label},
                                ensure_ascii=False,
                            )
                        )
                        await ws.send_str(json.dumps(_build_public_brain_status(), ensure_ascii=False))
                    elif msg.type in (web.WSMsgType.ERROR, web.WSMsgType.CLOSED):
                        break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.info("Cloud Brain 4G Relay offline (%s), retrying in %.0fs", str(exc)[:100], backoff)
        finally:
            ACTIVE_BRAIN_RELAY_WS = None
        await asyncio.sleep(backoff)
        backoff = min(15.0, backoff + 3.0)


async def on_startup(app: web.Application) -> None:
    sess = aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(family=socket.AF_INET, keepalive_timeout=120, ttl_dns_cache=300)
    )
    app[HTTP_SESSION_KEY] = sess
    app[KEEPALIVE_TASK_KEY] = asyncio.create_task(_tls_keepalive_loop(sess))
    if not EMBEDDED_IN_CLOUD:
        app[BRAIN_RELAY_TASK_KEY] = asyncio.create_task(_cloud_brain_relay_loop(sess))


async def on_cleanup(app: web.Application) -> None:
    for key in (BRAIN_RELAY_TASK_KEY, KEEPALIVE_TASK_KEY):
        t = app.get(key)
        if t:
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
    sess = app.get(HTTP_SESSION_KEY)
    if sess:
        await sess.close()


def create_app() -> web.Application:
    app = web.Application()
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    app.router.add_get("/health", handle_health)
    app.router.add_route("OPTIONS", "/health", handle_brain_options)
    app.router.add_get("/voices", handle_voices_get)
    app.router.add_route("OPTIONS", "/voices", handle_brain_options)
    app.router.add_post("/voice", handle_voice_post)
    app.router.add_route("OPTIONS", "/voice", handle_brain_options)
    app.router.add_get("/ota/", handle_ota)
    app.router.add_post("/ota/", handle_ota)
    app.router.add_get("/ota", handle_ota)
    app.router.add_post("/ota", handle_ota)
    app.router.add_get("/xiaozhi/v1/", handle_ws)
    app.router.add_get("/xiaozhi/v1", handle_ws)
    return app


def main() -> None:
    cfg = load_config()
    log.info(
        "Starting Otto Local Super-Brain on http://%s:%d (OTA: http://%s:%d/ota/)",
        cfg["host"],
        cfg["port"],
        cfg["lan_ip"],
        cfg["port"],
    )
    web.run_app(create_app(), host=cfg["host"], port=int(cfg["port"]), print=None)


if __name__ == "__main__":
    main()
