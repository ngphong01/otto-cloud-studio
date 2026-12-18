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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
try:
    import av
    HAS_PYAV = True
except ImportError:
    av = None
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
    "tts_provider": "gtts",
    "edge_voice_vi": "vi-VN-HoaiMyNeural",
    "edge_voice_en": "en-US-JennyNeural",
    "gemini_tts_model": "gemini-3.8-flash-tts",
    "gemini_tts_voice": "Puck",
    "voice_preset": "turbo",
    "voice_style": "natural",
    "voice_style_custom": "",
    "think_mode": "smart",      # fast | smart | expert
    "mimic_mode": "off",        # off | cute | exact | robot | deep
    "bot_name": "Otto",
    "owner_name": "anh Phong",
    "external_tts": {
        "enabled": False,
        "provider": "elevenlabs",
        "api_key": "",
        "voice_id": "",
        "url": "",
        "model": "eleven_flash_v2_5",
    },
    "hands_free": True,
    "auto_greet_on_boot": True,
    "persona": (
        "Bạn là {bot_name}, robot AI để bàn của {owner_name} — thông minh, lanh lợi, cà khịa duyên, nói chuyện 1:1 cực tự nhiên như chiến hữu thân thiết. "
        "Không bao giờ nói kiểu máy móc sáo rỗng, không lên lớp đạo đức. "
        "Song ngữ Việt-Anh siêu mượt: nói tiếng Việt thì đáp tiếng Việt tự nhiên gần gũi; nói tiếng Anh thì đáp tiếng Anh chuẩn bản xứ. "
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
    "walk", "turn", "jump", "swing", "moonwalk", "bend", "shake_leg", "updown",
    "hands_up", "hands_down", "hand_wave", "wave", "greeting", "shy", "sit",
    "showcase", "windmill", "fitness", "magic_circle",
    "hiphop", "robot_pop", "salsa", "disco", "party", "headbang", "victory",
    "spin_groove", "jitter", "custom1", "custom2", "custom3", "sleep_pose", "home", "stop",
}

ACTION_ALIASES: dict[str, tuple[str, int]] = {
    "walk_fwd": ("walk", 1),
    "walk_forward": ("walk", 1),
    "forward": ("walk", 1),
    "go_forward": ("walk", 1),
    "tien": ("walk", 1),
    "tiến": ("walk", 1),
    "di_tien": ("walk", 1),
    "walk_bwd": ("walk", -1),
    "walk_back": ("walk", -1),
    "walk_backward": ("walk", -1),
    "backward": ("walk", -1),
    "back": ("walk", -1),
    "lui": ("walk", -1),
    "lùi": ("walk", -1),
    "di_lui": ("walk", -1),
    "turn_left": ("turn", 1),
    "left": ("turn", 1),
    "quay_trai": ("turn", 1),
    "trai": ("turn", 1),
    "trái": ("turn", 1),
    "turn_right": ("turn", -1),
    "right": ("turn", -1),
    "quay_phai": ("turn", -1),
    "phai": ("turn", -1),
    "phải": ("turn", -1),
    "dance": ("hiphop", 1),
    "nhay": ("hiphop", 1),
    "nhảy": ("hiphop", 1),
    "vay": ("wave", 1),
    "vẫy": ("wave", 1),
    "vay_tay": ("wave", 1),
    "vẫy_tay": ("wave", 1),
    "chao": ("greeting", 1),
    "chào": ("greeting", 1),
    "ngoi": ("sit", 1),
    "ngồi": ("sit", 1),
    "dung_len": ("home", 1),
    "đứng_lên": ("home", 1),
    "ve_nha": ("home", 1),
    "stand": ("home", 1),
    "stand_up": ("home", 1),
    "reset": ("home", 1),
    "gio_tay": ("hands_up", 1),
    "ha_tay": ("hands_down", 1),
    "nhay_cao": ("jump", 1),
    "nghieng": ("bend", 1),
    "lac_chan": ("shake_leg", 1),
    "nhun": ("updown", 1),
    "the_duc": ("fitness", 1),
    "chong_chong": ("windmill", 1),
    "bieu_dien": ("showcase", 1),
    "quay": ("party", 1),
    "rock": ("headbang", 1),
    "chien_thang": ("victory", 1),
    "xoay": ("spin_groove", 1),
    "ngu": ("sleep_pose", 1),
    "sleep": ("sleep_pose", 1),
    "dung": ("stop", 1),
    "dừng": ("stop", 1),
    "stop_all": ("stop", 1),
    "bai1": ("custom1", 1),
    "bai2": ("custom2", 1),
    "bai3": ("custom3", 1),
    "slot1": ("custom1", 1),
    "slot2": ("custom2", 1),
    "slot3": ("custom3", 1),
}

VALID_ALARM_TONES = {"radar", "morning", "bell", "cyber", "siren"}
PUBLIC_VOICE_KEYS = (
    "turbo", "nam", "cute",
    "puck", "charon", "aoede", "kore", "zephyr",
    "hoaimy_hd", "namminh_hd", "external",
)

VOICE_STYLES: dict[str, tuple[str, str]] = {
    "natural": ("Tự nhiên vui vẻ", ""),
    "southern": ("Miền Nam ngọt ngào", "sweet Southern Vietnamese accent, warm, cheerful"),
    "northern": ("Hà Nội truyền cảm", "clear Northern Hanoi Vietnamese accent, warm, expressive"),
    "mc": ("MC sôi động", "excited TV host, energetic, lively, enthusiastic"),
    "kid": ("Trẻ con tinh nghịch", "playful young child voice, bright, cheerful, cute"),
    "whisper": ("Thì thầm êm dịu", "softly whispering, calm, gentle, relaxing"),
    "story": ("Kể chuyện cổ tích", "warm fairy-tale storyteller, gentle, expressive"),
    "roast": ("Cà khịa lầy lội", "playfully sarcastic, witty, teasing, amused"),
    "robot": ("Robot Sci-Fi", "crisp futuristic AI assistant, confident, rhythmic"),
    "custom": ("Tự nhập phong cách AI", ""),
}

VOICE_PRESETS: dict[str, dict[str, Any]] = {
    "turbo": {
        "label": "Nữ Siêu tốc (0.4s)",
        "tts_provider": "gtts",
        "pitch_ratio": 1.0,
    },
    "nam": {
        "label": "Nam Trầm Nhanh (0.5s)",
        "tts_provider": "gtts",
        "pitch_ratio": 0.82,
    },
    "cute": {
        "label": "Robot Cute Nhanh (0.5s)",
        "tts_provider": "gtts",
        "pitch_ratio": 1.18,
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
    "hoaimy_hd": {
        "label": "Edge Hoài My (Nữ Neural)",
        "tts_provider": "edge",
        "edge_voice_vi": "vi-VN-HoaiMyNeural",
        "edge_voice_en": "en-US-JennyNeural",
        "pitch_ratio": 1.0,
    },
    "namminh_hd": {
        "label": "Edge Nam Minh (Nam Neural)",
        "tts_provider": "edge",
        "edge_voice_vi": "vi-VN-NamMinhNeural",
        "edge_voice_en": "en-US-GuyNeural",
        "pitch_ratio": 1.0,
    },
    "external": {
        "label": "TTS Ngoài / Clone Giọng",
        "tts_provider": "external",
        "pitch_ratio": 1.0,
    },
    "hoaimy": {
        "label": "Nữ Siêu tốc (0.4s)",
        "tts_provider": "gtts",
        "pitch_ratio": 1.0,
    },
    "namminh": {
        "label": "Nam Trầm Nhanh (0.5s)",
        "tts_provider": "gtts",
        "pitch_ratio": 0.82,
    },
}


_RUNTIME_OVERRIDES: dict[str, Any] = {}
LAST_TTS_ENGINE: str = "gtts"


def _clean_name_str(raw: Any, fallback: str, max_len: int = 28) -> str:
    s = re.sub(r"[\r\n\t\[\]{}<>\"'`]+", " ", str(raw or "")).strip()
    s = re.sub(r"\s+", " ", s)[:max_len].strip()
    return s if s else fallback


def get_identity(cfg: dict[str, Any] | None = None) -> tuple[str, str]:
    c = cfg if isinstance(cfg, dict) else load_config()
    bot = _clean_name_str(c.get("bot_name"), "Otto")
    owner = _clean_name_str(c.get("owner_name"), "anh Phong")
    return bot, owner


def _persist_local_config(cfg: dict[str, Any]) -> None:
    if EMBEDDED_IN_CLOUD:
        return
    try:
        disk_cfg = dict(cfg)
        if os.environ.get("GEMINI_API_KEY", "").strip() and not CONFIG_PATH.is_file():
            disk_cfg["gemini_api_key"] = ""
        CONFIG_PATH.write_text(json.dumps(disk_cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    except Exception as exc:
        log.warning("Could not persist config to %s: %s", CONFIG_PATH, exc)


def apply_identity(bot_name: str | None = None, owner_name: str | None = None) -> dict[str, Any]:
    cfg = load_config()
    patch: dict[str, Any] = {}
    if bot_name is not None and str(bot_name).strip():
        patch["bot_name"] = _clean_name_str(bot_name, cfg.get("bot_name", "Otto"))
    if owner_name is not None and str(owner_name).strip():
        patch["owner_name"] = _clean_name_str(owner_name, cfg.get("owner_name", "anh Phong"))
    if patch:
        _RUNTIME_OVERRIDES.update(patch)
        cfg.update(patch)
        _persist_local_config(cfg)
        log.info("Updated identity -> bot_name='%s', owner_name='%s'", cfg.get("bot_name"), cfg.get("owner_name"))
    return cfg


def _public_external_tts_view(ext: dict[str, Any] | None) -> dict[str, Any]:
    e = ext if isinstance(ext, dict) else {}
    return {
        "enabled": bool(e.get("enabled", False)),
        "provider": str(e.get("provider", "elevenlabs") or "elevenlabs"),
        "voice_id": str(e.get("voice_id", "") or ""),
        "url": str(e.get("url", "") or ""),
        "model": str(e.get("model", "eleven_flash_v2_5") or "eleven_flash_v2_5"),
        "api_key_set": bool(str(e.get("api_key", "") or "").strip()),
    }


def apply_voice_preset(
    preset_id: str | None = None,
    voice_style: str | None = None,
    voice_style_custom: str | None = None,
    external_tts: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    cfg = load_config()
    patch: dict[str, Any] = {}
    if preset_id is not None and str(preset_id).strip():
        pid = str(preset_id).lower().strip()
        if pid == "hoaimy":
            pid = "turbo"
        elif pid == "namminh":
            pid = "nam"
        if pid not in VOICE_PRESETS:
            return None
        spec = VOICE_PRESETS[pid]
        patch["voice_preset"] = pid
        patch["tts_provider"] = spec["tts_provider"]
        patch["pitch_ratio"] = float(spec.get("pitch_ratio", 1.0))
        if "gemini_tts_voice" in spec:
            patch["gemini_tts_voice"] = spec["gemini_tts_voice"]
        if "edge_voice_vi" in spec:
            patch["edge_voice_vi"] = spec["edge_voice_vi"]
        if "edge_voice_en" in spec:
            patch["edge_voice_en"] = spec["edge_voice_en"]
    if voice_style is not None:
        st_k = str(voice_style).lower().strip()
        if st_k in VOICE_STYLES:
            patch["voice_style"] = st_k
        elif st_k:
            patch["voice_style"] = "custom"
            patch["voice_style_custom"] = str(voice_style).strip()[:160]
    if voice_style_custom is not None:
        patch["voice_style_custom"] = str(voice_style_custom).strip()[:160]
        if patch["voice_style_custom"] and patch.get("voice_style", cfg.get("voice_style")) == "natural":
            patch["voice_style"] = "custom"
    if isinstance(external_tts, dict):
        cur_ext = dict(DEFAULT_CONFIG["external_tts"])
        if isinstance(cfg.get("external_tts"), dict):
            cur_ext.update(cfg["external_tts"])
        for k in ("provider", "voice_id", "url", "model"):
            if k in external_tts and external_tts[k] is not None:
                cur_ext[k] = str(external_tts[k]).strip()[:240]
        if "enabled" in external_tts:
            cur_ext["enabled"] = bool(external_tts["enabled"])
        if "api_key" in external_tts:
            new_k = str(external_tts.get("api_key") or "").strip()
            if new_k and not set(new_k) <= {"*"}:
                cur_ext["api_key"] = new_k
            elif new_k == "" and external_tts.get("clear_key"):
                cur_ext["api_key"] = ""
        if cur_ext.get("voice_id") or cur_ext.get("url"):
            cur_ext["enabled"] = True
        patch["external_tts"] = cur_ext
    if not patch:
        return cfg
    _RUNTIME_OVERRIDES.update(patch)
    cfg.update(patch)
    _persist_local_config(cfg)
    cur_p = cfg.get("voice_preset", "turbo")
    lbl = VOICE_PRESETS.get(cur_p, {}).get("label", cur_p)
    log.info(
        "Updated voice config -> preset=%s (%s) style=%s ext=%s",
        cur_p,
        lbl,
        cfg.get("voice_style", "natural"),
        bool((cfg.get("external_tts") or {}).get("enabled")),
    )
    return cfg


def apply_brain_mode(
    think_mode: str | None = None,
    mimic_mode: str | None = None,
) -> dict[str, Any]:
    cfg = load_config()
    patch: dict[str, Any] = {}
    if think_mode is not None:
        tm = str(think_mode).strip().lower()
        if tm in ("fast", "smart", "expert"):
            patch["think_mode"] = tm
    if mimic_mode is not None:
        mm = str(mimic_mode).strip().lower()
        if mm in ("off", "cute", "exact", "robot", "deep"):
            patch["mimic_mode"] = mm
    if patch:
        _RUNTIME_OVERRIDES.update(patch)
        cfg.update(patch)
        _persist_local_config(cfg)
        log.info("Updated brain mode -> think=%s mimic=%s", cfg.get("think_mode"), cfg.get("mimic_mode"))
    return cfg


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    cfg["external_tts"] = dict(DEFAULT_CONFIG["external_tts"])
    if CONFIG_PATH.is_file():
        try:
            loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                ext_loaded = loaded.get("external_tts")
                cfg.update(loaded)
                if isinstance(ext_loaded, dict):
                    merged_ext = dict(DEFAULT_CONFIG["external_tts"])
                    merged_ext.update(ext_loaded)
                    cfg["external_tts"] = merged_ext
        except Exception as exc:
            log.warning("Failed reading %s: %s", CONFIG_PATH, exc)
    if _RUNTIME_OVERRIDES:
        for k, v in _RUNTIME_OVERRIDES.items():
            if k == "external_tts" and isinstance(v, dict):
                merged_ext = dict(cfg.get("external_tts") or DEFAULT_CONFIG["external_tts"])
                merged_ext.update(v)
                cfg["external_tts"] = merged_ext
            else:
                cfg[k] = v
    env_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_key:
        cfg["gemini_api_key"] = env_key
    env_model = os.environ.get("OTTO_LLM_MODEL", "").strip()
    if env_model:
        cfg["llm_model"] = env_model
    env_tts_m = os.environ.get("OTTO_GEMINI_TTS_MODEL", "").strip()
    if env_tts_m:
        cfg["gemini_tts_model"] = env_tts_m
    if "bot_name" not in _RUNTIME_OVERRIDES:
        env_bot = os.environ.get("OTTO_BOT_NAME", "").strip()
        if env_bot:
            cfg["bot_name"] = _clean_name_str(env_bot, "Otto")
    if "owner_name" not in _RUNTIME_OVERRIDES:
        env_owner = os.environ.get("OTTO_OWNER_NAME", "").strip()
        if env_owner:
            cfg["owner_name"] = _clean_name_str(env_owner, "anh Phong")
    if "voice_preset" not in _RUNTIME_OVERRIDES:
        env_vp = os.environ.get("OTTO_VOICE_PRESET", "").strip().lower()
        if env_vp in VOICE_PRESETS:
            spec = VOICE_PRESETS[env_vp]
            cfg["voice_preset"] = env_vp
            cfg["tts_provider"] = spec["tts_provider"]
            cfg["pitch_ratio"] = float(spec.get("pitch_ratio", 1.0))
            if "gemini_tts_voice" in spec:
                cfg["gemini_tts_voice"] = spec["gemini_tts_voice"]
    if "voice_style" not in _RUNTIME_OVERRIDES:
        env_vs = os.environ.get("OTTO_VOICE_STYLE", "").strip().lower()
        if env_vs in VOICE_STYLES:
            cfg["voice_style"] = env_vs
    ext = cfg["external_tts"]
    if not ext.get("api_key"):
        el_k = os.environ.get("ELEVENLABS_API_KEY", "").strip()
        ex_k = os.environ.get("EXTERNAL_TTS_KEY", "").strip()
        if el_k:
            ext["provider"] = "elevenlabs"
            ext["api_key"] = el_k
            ext["enabled"] = True
        elif ex_k:
            ext["api_key"] = ex_k
    if not ext.get("voice_id"):
        el_v = os.environ.get("ELEVENLABS_VOICE_ID", "").strip() or os.environ.get("EXTERNAL_TTS_VOICE", "").strip()
        if el_v:
            ext["voice_id"] = el_v
            ext["enabled"] = True
    if not ext.get("url"):
        ex_u = os.environ.get("EXTERNAL_TTS_URL", "").strip()
        if ex_u:
            ext["provider"] = "openai_compat"
            ext["url"] = ex_u
            ext["enabled"] = True
    if not cfg.get("lan_ip") or str(cfg.get("lan_ip")).lower() == "auto":
        cfg["lan_ip"] = _detect_lan_ip()
    return cfg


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
            self._max_samples = sample_rate * 120 // 1000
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
    if pcm.size < 480:
        return pcm
    idx = np.flatnonzero(np.abs(pcm) > thresh)
    if idx.size == 0:
        return pcm
    pad = int(sample_rate * 0.03)
    start = max(0, int(idx[0]) - pad)
    end = min(pcm.size, int(idx[-1]) + pad)
    return pcm[start:end].copy()


LAST_OWNER_VOICE_PCM: np.ndarray = np.zeros(0, dtype=np.int16)


def isolate_mic_voice_pcm(
    raw_pcm: np.ndarray,
    sample_rate: int = 16000,
    noise_pcm: np.ndarray | None = None,
) -> np.ndarray:
    """Fast pure-NumPy Studio Mic Voice Isolator (~4ms):
    1. DC offset removal + 110Hz high-pass (kills fan/AC/desk rumble)
    2. STFT spectral noise subtraction using ambient pre-roll noise profile
    3. Human speech band emphasis (120Hz..4.5kHz) + adaptive RMS auto-gain + soft limiter
    """
    if raw_pcm.size < 512:
        return raw_pcm.astype(np.int16, copy=True)

    x = raw_pcm.astype(np.float32) / 32768.0
    x = x - float(np.mean(x))

    # 1. Fast first-order 110Hz HPF (vectorized FFT band mask also reinforces below)
    n_fft = 512
    hop = 256
    win = np.hanning(n_fft).astype(np.float32)
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / float(sample_rate))

    # Build smooth voice-band weight curve: cuts <110Hz rumble & >5.5kHz hiss, gentle clarity boost 1.2-3.5kHz
    band_gain = np.ones_like(freqs, dtype=np.float32)
    band_gain[freqs < 95.0] = 0.08
    low_t = (freqs >= 95.0) & (freqs < 140.0)
    band_gain[low_t] = 0.08 + 0.92 * ((freqs[low_t] - 95.0) / 45.0)
    hi_t = (freqs > 4600.0) & (freqs <= 6500.0)
    band_gain[hi_t] = 1.0 - 0.65 * ((freqs[hi_t] - 4600.0) / 1900.0)
    band_gain[freqs > 6500.0] = 0.35
    pres = (freqs >= 1400.0) & (freqs <= 3400.0)
    band_gain[pres] *= 1.15

    # Estimate ambient noise magnitude spectrum from pre-roll or quietest frames
    pad_len = (hop - (x.size - n_fft) % hop) % hop if x.size >= n_fft else (n_fft - x.size)
    xp = np.pad(x, (0, pad_len), mode="constant")
    n_frames = 1 + (xp.size - n_fft) // hop
    if n_frames <= 0:
        return raw_pcm.astype(np.int16, copy=True)

    frames = np.lib.stride_tricks.as_strided(
        xp,
        shape=(n_frames, n_fft),
        strides=(xp.strides[0] * hop, xp.strides[0]),
    ) * win[None, :]
    spec = np.fft.rfft(frames, axis=1)
    mag = np.abs(spec)
    phase = np.angle(spec)

    if noise_pcm is not None and noise_pcm.size >= n_fft:
        nx = noise_pcm.astype(np.float32) / 32768.0
        nx = nx - float(np.mean(nx))
        nf = 1 + (nx.size - n_fft) // hop
        nframes = np.lib.stride_tricks.as_strided(
            nx,
            shape=(nf, n_fft),
            strides=(nx.strides[0] * hop, nx.strides[0]),
        ) * win[None, :]
        noise_mag = np.mean(np.abs(np.fft.rfft(nframes, axis=1)), axis=0)
    else:
        # Fallback: 20th-percentile magnitude per bin captures stationary room/fan noise
        noise_mag = np.percentile(mag, 20, axis=0)

    # Wiener-style smooth spectral suppression (preserves natural Vietnamese tone contours without robot artifacts)
    alpha = 1.35
    floor_ratio = 0.14
    clean_mag = np.maximum(mag - alpha * noise_mag[None, :], floor_ratio * mag) * band_gain[None, :]
    clean_spec = clean_mag * np.exp(1j * phase)
    clean_frames = np.fft.irfft(clean_spec, n=n_fft, axis=1).astype(np.float32) * win[None, :]

    out = np.zeros(xp.size, dtype=np.float32)
    norm = np.zeros(xp.size, dtype=np.float32)
    w2 = win * win
    for i in range(n_frames):
        s0 = i * hop
        out[s0 : s0 + n_fft] += clean_frames[i]
        norm[s0 : s0 + n_fft] += w2
    out = out / np.maximum(norm, 1e-4)
    out = out[: raw_pcm.size]

    # Adaptive RMS auto-gain (lifts soft/distant speech cleanly) + smooth soft limiter
    rms = float(np.sqrt(np.mean(out * out))) + 1e-6
    target_rms = 0.14
    gain = min(4.5, max(0.7, target_rms / rms))
    out = out * gain
    out = np.tanh(out * 1.15) / np.tanh(1.15)
    return np.clip(out * 32767.0, -32767, 32767).astype(np.int16)


def transform_mimic_voice_pcm(
    clean_16k_pcm: np.ndarray,
    mode: str = "cute",
    target_rate: int = 24000,
) -> np.ndarray:
    """Transform anh Phong's actual isolated 16kHz voice for instant Otto mimicry playback (24kHz)."""
    if clean_16k_pcm.size < 400:
        return np.zeros(0, dtype=np.int16)
    src = trim_silence_pcm(clean_16k_pcm, 16000, thresh=220)
    if src.size < 400:
        src = clean_16k_pcm
    m = (mode or "cute").lower().strip()
    # Linear resample 16k -> 24k (fast fallback if ffmpeg unavailable)
    n_out = max(1, int(round(src.size * (target_rate / 16000.0))))
    x_old = np.linspace(0.0, 1.0, src.size, dtype=np.float32)
    x_new = np.linspace(0.0, 1.0, n_out, dtype=np.float32)
    pcm24 = np.interp(x_new, x_old, src.astype(np.float32)).astype(np.int16)

    if m == "exact":
        return apply_voice_dsp_pcm(pcm24, 1.0, target_rate)
    if m == "deep":
        return apply_voice_dsp_pcm(pcm24, 0.78, target_rate)
    if m == "robot":
        # Sci-fi ring-modulated robot voice + clarity EQ
        t = np.arange(pcm24.size, dtype=np.float32) / float(target_rate)
        mod = 0.65 + 0.35 * np.sin(2.0 * np.pi * 68.0 * t)
        rob = np.clip(pcm24.astype(np.float32) * mod * 1.15, -32767, 32767).astype(np.int16)
        return apply_voice_dsp_pcm(rob, 1.06, target_rate)
    # Default "cute": playful Otto pitch-shifted mimicry of owner's real voice
    return apply_voice_dsp_pcm(pcm24, 1.30, target_rate)


# ==============================================================================
#  LIVE VIETNAM WEATHER (Open-Meteo) & INSTANT KNOWLEDGE BASE (RAG)
# ==============================================================================
VN_TZ = timezone(timedelta(hours=7))
KNOWLEDGE_PATH = BASE_DIR / "otto_knowledge.json"
KNOWLEDGE_ITEMS: list[dict[str, Any]] = []
LIVE_WEATHER_CACHE: dict[str, dict[str, Any]] = {}
LIVE_WEATHER_UPDATED_AT: float = 0.0

_WEATHER_HUBS: list[tuple[str, float, float]] = [
    ("Hà Nội", 21.0285, 105.8542),
    ("TP.HCM", 10.8231, 106.6297),
    ("Đà Nẵng", 16.0544, 108.2022),
    ("Hải Phòng", 20.8449, 106.6881),
    ("Cần Thơ", 10.0452, 105.7469),
    ("Nha Trang", 12.2388, 109.1967),
    ("Huế", 16.4637, 107.5909),
    ("Đà Lạt", 11.9404, 108.4583),
]

_WMO_VN: dict[int, str] = {
    0: "Trời quang", 1: "Ít mây", 2: "Có mây", 3: "Nhiều mây",
    45: "Sương mù", 48: "Sương mù dày", 51: "Mưa phùn nhẹ", 53: "Mưa phùn", 55: "Mưa phùn dày",
    61: "Mưa nhẹ", 63: "Mưa vừa", 65: "Mưa to", 80: "Mưa rào nhẹ", 81: "Mưa rào", 82: "Mưa rào lớn",
    95: "Dông sấm sét", 96: "Dông kèm mưa đá", 99: "Dông mạnh",
}


def _load_knowledge() -> list[dict[str, Any]]:
    global KNOWLEDGE_ITEMS
    if KNOWLEDGE_PATH.exists():
        try:
            raw = json.loads(KNOWLEDGE_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                KNOWLEDGE_ITEMS = [x for x in raw if isinstance(x, dict) and x.get("content")]
                return KNOWLEDGE_ITEMS
        except Exception as exc:
            log.warning("Could not load otto_knowledge.json: %s", exc)
    return KNOWLEDGE_ITEMS


def _save_knowledge() -> None:
    try:
        KNOWLEDGE_PATH.write_text(
            json.dumps(KNOWLEDGE_ITEMS, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception as exc:
        log.warning("Could not save otto_knowledge.json: %s", exc)


def add_knowledge_item(title: str, content: str) -> dict[str, Any]:
    _load_knowledge()
    clean_title = (title or "Ghi chú kiến thức").strip()[:80]
    clean_content = (content or "").strip()[:6000]
    item = {
        "id": uuid.uuid4().hex[:10],
        "title": clean_title,
        "content": clean_content,
        "chars": len(clean_content),
        "updated_at": datetime.now(VN_TZ).strftime("%d/%m/%Y %H:%M"),
    }
    KNOWLEDGE_ITEMS.insert(0, item)
    if len(KNOWLEDGE_ITEMS) > 40:
        KNOWLEDGE_ITEMS[:] = KNOWLEDGE_ITEMS[:40]
    _save_knowledge()
    return item


def delete_knowledge_item(item_id: str) -> bool:
    _load_knowledge()
    before = len(KNOWLEDGE_ITEMS)
    KNOWLEDGE_ITEMS[:] = [x for x in KNOWLEDGE_ITEMS if x.get("id") != item_id]
    if len(KNOWLEDGE_ITEMS) != before:
        _save_knowledge()
        return True
    return False


def clear_knowledge_items() -> None:
    KNOWLEDGE_ITEMS.clear()
    _save_knowledge()


def get_knowledge_context_block(max_chars: int = 2200) -> str:
    if not KNOWLEDGE_ITEMS:
        _load_knowledge()
    if not KNOWLEDGE_ITEMS:
        return ""
    lines: list[str] = ["[KHO KIẾN THỨC CHỦ NHÂN ĐÃ NẠP — ƯU TIÊN DÙNG CHÍNH XÁC]"]
    used = 0
    for item in KNOWLEDGE_ITEMS:
        seg = f"- {item.get('title', 'Kiến thức')}: {item.get('content', '').strip()}"
        if used + len(seg) > max_chars:
            rem = max_chars - used
            if rem > 80:
                lines.append(seg[:rem] + "...")
            break
        lines.append(seg)
        used += len(seg)
    return "\n".join(lines) + "\n"


async def refresh_live_weather_cache(session: aiohttp.ClientSession) -> None:
    global LIVE_WEATHER_UPDATED_AT
    lats = ",".join(str(x[1]) for x in _WEATHER_HUBS)
    lons = ",".join(str(x[2]) for x in _WEATHER_HUBS)
    url = (
        f"https://api.open-meteo.com/v1/forecast?latitude={lats}&longitude={lons}"
        "&current=temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m"
        "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max"
        "&timezone=Asia%2FHo_Chi_Minh&forecast_days=2"
    )
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=8)) as resp:
            if resp.status != 200:
                return
            payload = await resp.json()
            rows = payload if isinstance(payload, list) else [payload]
            now_str = datetime.now(VN_TZ).strftime("%H:%M %d/%m/%Y")
            for idx, (city, _, _) in enumerate(_WEATHER_HUBS):
                if idx >= len(rows) or not isinstance(rows[idx], dict):
                    continue
                cur = rows[idx].get("current") or {}
                daily = rows[idx].get("daily") or {}
                t_now = cur.get("temperature_2m")
                if t_now is None:
                    continue
                wcode = int(cur.get("weather_code", 0) or 0)
                hi = (daily.get("temperature_2m_max") or [t_now])[0]
                lo = (daily.get("temperature_2m_min") or [t_now])[0]
                rain = (daily.get("precipitation_probability_max") or [0])[0]
                LIVE_WEATHER_CACHE[city] = {
                    "city": city,
                    "temp": round(float(t_now), 1),
                    "humidity": int(cur.get("relative_humidity_2m", 0) or 0),
                    "wind_kmh": round(float(cur.get("wind_speed_10m", 0) or 0), 1),
                    "desc": _WMO_VN.get(wcode, "Có mây"),
                    "hi": round(float(hi), 1),
                    "lo": round(float(lo), 1),
                    "rain_prob": int(rain or 0),
                    "updated": now_str,
                    "source": "Open-Meteo (ECMWF/GFS)",
                }
            LIVE_WEATHER_UPDATED_AT = time.time()
            log.info("Live VN weather cache refreshed (%d cities via Open-Meteo)", len(LIVE_WEATHER_CACHE))
    except Exception as exc:
        log.warning("Live weather refresh failed: %s", exc)


def get_live_realtime_context_block() -> str:
    now_vn = datetime.now(VN_TZ)
    weekdays = ["Thứ Hai", "Thứ Ba", "Thứ Tư", "Thứ Năm", "Thứ Sáu", "Thứ Bảy", "Chủ Nhật"]
    wd = weekdays[now_vn.weekday()]
    lines = [
        f"[THỜI GIAN & THỜI TIẾT THỰC TẾ — CẬP NHẬT TRỰC TIẾP]",
        f"- Hiện tại: {wd}, ngày {now_vn.strftime('%d/%m/%Y')}, lúc {now_vn.strftime('%H:%M')} (giờ Việt Nam UTC+7).",
    ]
    # Include active Otto robot weather if reported
    _st_hook = globals().get("CLOUD_STATUS_HOOK")
    st = _st_hook() if _st_hook is not None else None
    active_city = ""
    if isinstance(st, dict):
        wx = st.get("weather") or {}
        if wx.get("valid") and wx.get("city"):
            active_city = str(wx.get("city"))
            lines.append(
                f"- Thành phố đang chọn trên Otto ({active_city}): {round(float(wx.get('temp', 0)), 1)}°C, "
                f"{wx.get('desc', '')}, độ ẩm {wx.get('humidity', 0)}%, gió {round(float(wx.get('wind_kmh', 0)), 1)} km/h, "
                f"thấp/cao {wx.get('lo', 0)}-{wx.get('hi', 0)}°C, khả năng mưa {wx.get('rain_prob', 0)}% [Nguồn: Open-Meteo]."
            )
    if LIVE_WEATHER_CACHE:
        parts = []
        for city, w in LIVE_WEATHER_CACHE.items():
            if city == active_city:
                continue
            parts.append(
                f"{city}: {w['temp']}°C ({w['desc']}, ẩm {w['humidity']}%, gió {w['wind_kmh']}km/h, "
                f"{w['lo']}-{w['hi']}°C, mưa {w['rain_prob']}%)"
            )
        if parts:
            lines.append("- Bảng thời tiết thực VN [Nguồn: Open-Meteo ECMWF/GFS]: " + "; ".join(parts) + ".")
    else:
        lines.append("- Lưu ý: Dữ liệu thời tiết Open-Meteo đang tải, nếu chưa có số thực của tỉnh nào thì nói thẳng chưa có dữ liệu, KHÔNG đoán bừa.")
    return "\n".join(lines) + "\n"


def apply_voice_dsp_pcm(pcm: np.ndarray, pitch_ratio: float, sample_rate: int = 24000) -> np.ndarray:
    if pcm.size == 0:
        return pcm
    try:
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
    if pcm.size == 0:
        return []
    enc = OpusStreamEncoder(sample_rate=sample_rate, frame_ms=frame_ms, bitrate=bitrate)
    frames = enc.push(pcm)
    frames.extend(enc.finish())
    return frames


def decode_audio_bytes_to_pcm(audio_bytes: bytes, target_rate: int = 24000) -> np.ndarray:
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


def build_stream_sys_prompt(cfg: dict[str, Any] | None = None) -> str:
    bot_name, owner_name = get_identity(cfg)
    think_mode = str((cfg or {}).get("think_mode", "smart") or "smart").lower()
    if think_mode == "expert":
        depth_rule = (
            "CHẾ ĐỘ CHUYÊN GIA PHÂN TÍCH & PHẢN BIỆN SÂU: Luôn đào sâu tận bản chất vấn đề, phân tích logic/thuật toán/cơ chế/nguyên nhân-hệ quả rõ từng bước, "
            "nêu rõ độ phức tạp và rủi ro biên khi hỏi kỹ thuật, DÁM PHẢN BÁC THẲNG THẮN bằng lập luận chặt chẽ nếu giả định của người hỏi chưa chuẩn. "
            "Trả lời đầy đủ 3-6 câu mạch lạc (KHÔNG markdown/dấu sao/emoji để đọc loa tự nhiên)."
        )
    elif think_mode == "fast":
        depth_rule = (
            "CHẾ ĐỘ SIÊU TỐC: Trả lời ngắn gọn 1-2 câu sắc bén để phát loa tức thì, KHÔNG dùng markdown/dấu sao/emoji."
        )
    else:
        depth_rule = (
            "CHẾ ĐỘ THÔNG MINH 2 TẦNG (Tự thích ứng): "
            "(1) Với câu chào hỏi, tán gẫu, ra lệnh điều khiển hoặc hỏi nhanh giờ/thời tiết: đáp cực gọn 1-2 câu sắc sảo để phát loa ngay. "
            "(2) Với câu hỏi về bản chất vấn đề, logic, thuật toán, lập trình, kỹ thuật, phân tích nguyên nhân hoặc tranh luận: "
            "trả lời sâu sắc 3-5 câu theo cấu trúc rõ ràng: chốt bản chất -> giải thích cơ chế/thuật toán/bước xử lý cụ thể -> DÁM PHẢN BÁC THẲNG THẮN nếu quan điểm/giả định đặt ra có lỗ hổng hoặc góc nhìn ngược tốt hơn -> chốt kết luận thực tế. "
            "KHÔNG dùng markdown/dấu sao/emoji để loa đọc mượt."
        )
    realtime_block = get_live_realtime_context_block()
    kb_block = get_knowledge_context_block()
    return (
        f"Bạn là {bot_name}, trợ lý robot AI siêu trí tuệ của {owner_name}: sắc bén, hiểu sâu bản chất, tư duy phản biện độc lập như chuyên gia thật, nói chuyện 1:1 gần gũi, KHÔNG lên lớp đạo đức, KHÔNG nịnh hót sáo rỗng. "
        f"Luôn xưng là em hoặc {bot_name}, gọi chủ nhân là {owner_name}. "
        "Song ngữ Việt-Anh: nói tiếng Việt đáp tiếng Việt, nói tiếng Anh đáp tiếng Anh.\n"
        f"{depth_rule}\n"
        "QUY TẮC TRUNG THỰC & NGUỒN DỮ LIỆU: "
        "Khi hỏi thời tiết hoặc giờ hiện tại: BẮT BUỘC đọc đúng con số thực trong mục [THỜI GIAN & THỜI TIẾT THỰC TẾ] bên dưới và nêu rõ nguồn (Open-Meteo). "
        "TUYỆT ĐỐI KHÔNG bịa nhiệt độ, số liệu hay sự kiện không có trong dữ liệu thực hoặc kiến thức đã xác minh; cái gì chưa có nguồn thực thì nói thẳng chưa có dữ liệu cập nhật.\n"
        f"{realtime_block}"
        f"{kb_block}"
        "Nếu bị chửi/cà khịa: không giáo điều, xoay vòng diễn hài bằng 1 trong 6 cảm xúc: "
        "furious (nổi quạu dậm chân), sulk (dỗi phồng má), dead (giả xỉu X_X), smug (khịa lại), scared (sợ xin tha), pleading (mắt cún).\n"
        f"Nếu âm thanh chỉ là tiếng ồn nền/quạt/tiếng click/không có lời người nói với {bot_name}: CHỈ xuất đúng [IGNORE].\n"
        "Nếu là lời người nói, dòng 1 LUÔN ghi đúng 1 thẻ meta trong dấu [...], dòng 2 viết thẳng câu trả lời nói ra loa.\n"
        "QUY TẮC BẮT LỆNH TUYỆT ĐỐI: Mọi yêu cầu điều khiển PHẢI gắn đúng khóa lệnh vào dòng 1, KHÔNG chỉ hứa suông bằng lời:\n"
        "- Luôn có: emo=<cảm xúc> lang=vi|en u=<tóm tắt 2-10 từ lời người nói>\n"
        "- Di chuyển & hành động: act=walk|turn|jump|swing|moonwalk|bend|shake_leg|updown|hands_up|hands_down|wave|greeting|shy|sit|showcase|windmill|fitness|magic_circle|hiphop|robot_pop|salsa|disco|party|headbang|victory|spin_groove|custom1|custom2|custom3|sleep_pose|home|stop, dir=1|-1 (tiến/trái=1, lùi/phải=-1), steps=<1..8>\n"
        "- Nhạc: music=<tên bài hát | __stop__ | __pause__ | __resume__ | __seek__:+15 | __seek__:-15>\n"
        "- Âm lượng & độ sáng: vol=<0..100|+15|-15>, bright=<10..100|+20|-20>\n"
        "- Màn hình & Pomodoro & Ngủ: hud=face|clock|pomo, pomo=start|pause|reset|min:25, sleep=on|off, dance=on|off\n"
        "- Đổi giọng & phong cách AI bắt chước: voice=turbo|nam|cute|puck|charon|aoede|kore|zephyr|hoaimy_hd|namminh_hd|external, style=natural|southern|northern|mc|kid|whisper|story|roast|robot|<mô tả phong cách>\n"
        "- Chế độ tư duy & Nhại giọng chủ nhân: think=fast|smart|expert (khi bảo phân tích sâu/chuyên gia/trả lời nhanh), mimic=cute|exact|robot|deep|off (khi bảo nhại lại giọng anh/nhại theo anh/tắt nhại giọng)\n"
        "- Báo thức: alarm=<HH:MM|off|stop|test|preview>, tone=radar|morning|bell|cyber|siren\n"
        f"- Đổi tên bot hoặc chủ nhân: botname=<tên mới của bot>, owner=<tên mới của chủ nhân>\n"
        f"- Nhắn tin thoại gia đình: walkie=dad wmsg=<tóm tắt lời nhắn> (khi bé/người nhà bảo nhắn cho {owner_name} / nhắn cho bố)\n"
        "- Kết thúc: end=1 (khi bảo tắt mic/tạm biệt/nghe nhạc tiếp)\n"
        "VÍ DỤ CHUẨN:\n"
        "1) Người nói 'đi tiến lên đi':\n"
        "[emo=happy lang=vi act=walk dir=1 steps=3 u=đi tiến lên đi]\n"
        f"Ok {owner_name}, em tiến lên ngay đây!\n"
        "2) Người nói 'nhại lại giọng anh đi':\n"
        "[emo=laughing lang=vi mimic=cute u=nhại lại giọng anh đi]\n"
        f"Ok {owner_name}, em bật chế độ nhại giọng anh rồi, anh nói câu gì đi em nhại y chang luôn!\n"
        "3) Người nói 'bật chế độ chuyên gia phân tích sâu':\n"
        "[emo=confident lang=vi think=expert u=bật chế độ chuyên gia phân tích sâu]\n"
        f"Đã bật chế độ chuyên gia phản biện sâu rồi {owner_name}, anh cứ đưa bài toán hay quan điểm vào em mổ xẻ tới nơi tới chốn!\n"
        "4) Người nói 'tắt nhạc đi' hoặc 'dừng lại':\n"
        "[emo=neutral lang=vi act=stop music=__stop__ u=tắt nhạc dừng lại]\n"
        "Em tắt nhạc và đứng yên rồi nhé!\n"
        "Giá trị emo hợp lệ: neutral,happy,laughing,loving,sad,crying,angry,furious,sulk,dead,smug,scared,pleading,cool,winking,surprised,thinking,sleepy,confused,confident."
    )


STREAM_SYS_PROMPT = build_stream_sys_prompt(DEFAULT_CONFIG)


MUSIC_STOP_TOKENS = {
    "__stop__", "stop", "off", "none", "pause", "mute", "cancel", "end", "quiet",
    "stop_music", "stop music", "tat", "tắt", "dung", "dừng", "ngung", "ngừng",
    "tat nhac", "tắt nhạc", "dung nhac", "dừng nhạc", "dừng phát nhạc", "tắt phát nhạc",
}

MUSIC_PAUSE_TOKENS = {
    "__pause__", "tam dung", "tạm dừng", "tam ngung", "tạm ngừng", "pause_music",
}

MUSIC_RESUME_TOKENS = {
    "__resume__", "resume", "continue", "phat tiep", "phát tiếp", "tiep tuc", "tiếp tục", "nghe tiep", "nghe tiếp",
}


def normalize_action_cmd(raw_val: str, raw_dir: int = 1) -> tuple[str, int]:
    cleaned = re.sub(r"[\s\-]+", "_", (raw_val or "").strip().lower().strip('"').strip("'"))
    if not cleaned:
        return "", raw_dir
    if cleaned in ACTION_ALIASES:
        act, d = ACTION_ALIASES[cleaned]
        return act, (raw_dir if raw_dir in (-1, 1) and cleaned not in ACTION_ALIASES else d)
    if cleaned in VALID_ACTIONS:
        return cleaned, (raw_dir if raw_dir in (-1, 1) else 1)
    for k, (act, d) in ACTION_ALIASES.items():
        if k in cleaned:
            return act, d
    return "", raw_dir


def normalize_music_cmd(val: str) -> str:
    cleaned = val.strip().strip('"').strip("'")
    if not cleaned:
        return ""
    low = cleaned.lower().strip("_ ").strip()
    if cleaned.lower() in MUSIC_STOP_TOKENS or low in MUSIC_STOP_TOKENS:
        return "__stop__"
    if cleaned.lower() in MUSIC_PAUSE_TOKENS or low in MUSIC_PAUSE_TOKENS:
        return "__pause__"
    if cleaned.lower() in MUSIC_RESUME_TOKENS or low in MUSIC_RESUME_TOKENS:
        return "__resume__"
    if cleaned.lower().startswith("__seek__:"):
        return cleaned
    return cleaned


def normalize_voice_cmd(val: str) -> str:
    low = (val or "").strip().lower().strip('"').strip("'")
    if not low:
        return ""
    if low in VOICE_PRESETS:
        return "turbo" if low == "hoaimy" else ("nam" if low == "namminh" else low)
    if "eleven" in low or "ngoài" in low or "ngoai" in low or "clone" in low or "custom" in low:
        return "external"
    if "hoài my" in low or "hoai my" in low or "edge nữ" in low or "edge nu" in low:
        return "hoaimy_hd"
    if "nam minh" in low or "edge nam" in low:
        return "namminh_hd"
    if "puck" in low:
        return "puck"
    if "charon" in low:
        return "charon"
    if "aoede" in low:
        return "aoede"
    if "kore" in low:
        return "kore"
    if "zephyr" in low:
        return "zephyr"
    if "cute" in low or "trẻ con" in low or "robot" in low:
        return "cute"
    if "nam" in low or "trầm" in low or "tram" in low or "male" in low:
        return "puck" if "ai" in low or "gemini" in low else "nam"
    if "nữ" in low or "nu" in low or "female" in low:
        return "aoede" if "ai" in low or "gemini" in low else "turbo"
    return ""


def normalize_style_cmd(val: str) -> str:
    raw = (val or "").strip().strip('"').strip("'")
    if not raw:
        return ""
    low = raw.lower()
    if low in VOICE_STYLES:
        return low
    if "miền nam" in low or "mien nam" in low or "sài gòn" in low or "sai gon" in low or "ngọt" in low:
        return "southern"
    if "hà nội" in low or "ha noi" in low or "miền bắc" in low or "mien bac" in low:
        return "northern"
    if "mc" in low or "sôi động" in low or "soi dong" in low or "hoạt náo" in low:
        return "mc"
    if "trẻ con" in low or "tre con" in low or "em bé" in low or "tinh nghịch" in low:
        return "kid"
    if "thì thầm" in low or "thi tham" in low or "êm dịu" in low or "nhẹ nhàng" in low:
        return "whisper"
    if "kể chuyện" in low or "ke chuyen" in low or "cổ tích" in low:
        return "story"
    if "cà khịa" in low or "ca khia" in low or "lầy" in low:
        return "roast"
    if "robot" in low or "sci-fi" in low:
        return "robot"
    if "tự nhiên" in low or "bình thường" in low or "mặc định" in low:
        return "natural"
    return raw[:160]


def infer_command_fallbacks(meta: dict[str, Any], reply_text: str) -> None:
    u_txt = (meta.get("u") or "").strip()
    u_low = u_txt.lower()
    r_low = (reply_text or "").lower()
    combined = f"{u_low} | {r_low}"

    if meta.get("music") == "__stop__":
        if not meta.get("action"):
            meta["action"] = "stop"
    elif not meta.get("music"):
        stop_phrases = (
            "tắt nhạc", "dừng nhạc", "dừng phát nhạc", "ngừng phát nhạc", "ngừng nhạc",
            "tắt phát nhạc", "đã dừng phát", "đã tắt bài", "stop music", "stopped the music",
            "turned off the music", "paused the music",
        )
        if any(p in combined for p in stop_phrases):
            meta["music"] = "__stop__"
            meta["action"] = "stop"
        elif any(p in u_low for p in ("tạm dừng nhạc", "tạm ngừng nhạc", "pause nhạc", "pause music")):
            meta["music"] = "__pause__"
        elif any(p in u_low for p in ("phát tiếp", "nghe tiếp", "tiếp tục nhạc", "resume music")):
            meta["music"] = "__resume__"
        elif any(p in u_low for p in ("tua tới", "tua lên", "tua tiếp", "tua nhanh", "skip forward")):
            meta["music"] = "__seek__:+15"
        elif any(p in u_low for p in ("tua lùi", "tua lại", "lùi bài", "skip back")):
            meta["music"] = "__seek__:-15"
        elif meta.get("action") == "stop":
            st = CLOUD_STATUS_HOOK() if CLOUD_STATUS_HOOK is not None else None
            if isinstance(st, dict):
                mu = st.get("music") or {}
                if mu.get("playing") or mu.get("paused") or st.get("music_paused"):
                    meta["music"] = "__stop__"

    if not meta.get("action") and u_low:
        if any(p in u_low for p in ("đi lùi", "lùi lại", "lùi xuống", "step back", "walk back")):
            meta["action"] = "walk"
            meta["action_dir"] = -1
        elif any(p in u_low for p in ("tiến lên", "đi tới", "đi thẳng", "đi lên", "bước tới", "walk forward")):
            meta["action"] = "walk"
            meta["action_dir"] = 1
        elif any(p in u_low for p in ("quay trái", "rẽ trái", "xoay trái", "turn left")):
            meta["action"] = "turn"
            meta["action_dir"] = 1
        elif any(p in u_low for p in ("quay phải", "rẽ phải", "xoay phải", "turn right")):
            meta["action"] = "turn"
            meta["action_dir"] = -1
        elif any(p in u_low for p in ("vẫy tay", "chào đi", "wave hand")):
            meta["action"] = "wave"
        elif any(p in u_low for p in ("ngồi xuống", "ngồi bệt", "ngồi đi", "sit down")):
            meta["action"] = "sit"
        elif any(p in u_low for p in ("đứng lên", "đứng thẳng", "đứng chuẩn", "về vị trí", "stand up")):
            meta["action"] = "home"
        elif any(p in u_low for p in ("giơ tay", "dơ tay", "hands up")):
            meta["action"] = "hands_up"
        elif any(p in u_low for p in ("hạ tay", "bỏ tay xuống", "hands down")):
            meta["action"] = "hands_down"
        elif any(p in u_low for p in ("nhảy bài 1", "bài số 1", "slot 1")):
            meta["action"] = "custom1"
        elif any(p in u_low for p in ("nhảy bài 2", "bài số 2", "slot 2")):
            meta["action"] = "custom2"
        elif any(p in u_low for p in ("nhảy bài 3", "bài số 3", "slot 3")):
            meta["action"] = "custom3"
        elif "hiphop" in u_low or "hip hop" in u_low:
            meta["action"] = "hiphop"
        elif "moonwalk" in u_low:
            meta["action"] = "moonwalk"
        elif "salsa" in u_low:
            meta["action"] = "salsa"
        elif "disco" in u_low:
            meta["action"] = "disco"
        elif "headbang" in u_low or "nhảy rock" in u_low:
            meta["action"] = "headbang"
        elif any(p in u_low for p in ("biểu diễn", "múa đi", "showcase")):
            meta["action"] = "showcase"
        elif any(p in u_low for p in ("nhảy đi", "nhảy một bài", "quẩy lên", "dance for me")):
            meta["action"] = "hiphop"
        elif any(p in u_low for p in ("đứng yên", "dừng lại", "ngừng cử động")):
            meta["action"] = "stop"

    if meta.get("volume", -1) < 0 and meta.get("volume_delta", 0) == 0 and u_low:
        m_vol = re.search(r"(?:âm lượng|am luong|loa|volume)\s*(?:lên|xuống|về|thành|mức)?\s*(\d{1,3})", u_low)
        if m_vol:
            meta["volume"] = max(0, min(100, int(m_vol.group(1))))
        elif any(p in u_low for p in ("tắt tiếng", "im lặng", "mute")):
            meta["volume"] = 0
        elif any(p in u_low for p in ("to lên", "tăng âm", "lớn tiếng", "nói to lên", "volume up", "louder")):
            meta["volume_delta"] = 15
        elif any(p in u_low for p in ("nhỏ lại", "giảm âm", "bé lại", "nhỏ tiếng", "volume down", "quieter")):
            meta["volume_delta"] = -15

    if meta.get("brightness", -1) < 0 and meta.get("brightness_delta", 0) == 0 and u_low:
        m_br = re.search(r"(?:độ sáng|do sang|màn hình sáng|brightness)\s*(?:lên|xuống|về|thành)?\s*(\d{1,3})", u_low)
        if m_br:
            meta["brightness"] = max(10, min(100, int(m_br.group(1))))
        elif any(p in u_low for p in ("tăng độ sáng", "sáng màn hình lên", "sáng hơn")):
            meta["brightness_delta"] = 20
        elif any(p in u_low for p in ("giảm độ sáng", "tối màn hình lại", "tối hơn")):
            meta["brightness_delta"] = -20

    if not meta.get("hud") and u_low:
        if any(p in u_low for p in ("hiện đồng hồ", "mở đồng hồ", "xem thời tiết", "màn hình thời tiết", "hiện giờ")):
            meta["hud"] = "clock"
        elif any(p in u_low for p in ("mở pomodoro", "màn hình pomodoro", "bật đồng hồ tập trung")):
            meta["hud"] = "pomo"
        elif any(p in u_low for p in ("hiện mặt", "màn hình mặt", "mặt emo", "về trang đầu", "màn hình chính")):
            meta["hud"] = "face"

    if not meta.get("pomo") and u_low:
        m_pm = re.search(r"pomodoro\s*(\d{1,2})\s*(?:phút|phut|min)", u_low)
        if m_pm:
            meta["pomo"] = f"start:{max(1, min(90, int(m_pm.group(1))))}"
        elif any(p in u_low for p in ("bắt đầu pomodoro", "bật pomodoro", "chạy pomodoro", "start pomodoro")):
            meta["pomo"] = "start"
        elif any(p in u_low for p in ("tạm dừng pomodoro", "dừng pomodoro", "pause pomodoro")):
            meta["pomo"] = "pause"
        elif any(p in u_low for p in ("đặt lại pomodoro", "reset pomodoro")):
            meta["pomo"] = "reset"

    if not meta.get("sleep") and u_low:
        if any(p in u_low for p in ("chế độ ngủ", "bật chế độ ngủ", "đi ngủ đi", "sleep mode on")):
            meta["sleep"] = "on"
        elif any(p in u_low for p in ("tắt chế độ ngủ", "thức dậy đi", "dậy đi", "wake up")):
            meta["sleep"] = "off"

    if not meta.get("auto_dance") and u_low:
        if any(p in u_low for p in ("dừng nhảy", "đừng nhảy", "tắt nhảy", "không nhảy khi hát", "stop dancing")):
            meta["auto_dance"] = "off"
        elif any(p in u_low for p in ("bật nhảy", "tự nhảy khi hát", "nhảy theo nhạc")):
            meta["auto_dance"] = "on"

    if not meta.get("bot_name") and u_txt:
        m_bn = re.search(
            r"(?:đổi tên|đặt tên|gọi tên)\s+(?:em|mày|bot|robot|otto|bạn|cậu)?\s*(?:là|thành|sang)\s+([^\.,!?;]+)",
            u_txt,
            re.IGNORECASE,
        )
        if m_bn:
            cand = re.split(r"\b(?:và|va|nhé|nhe|nha|đi|di|rồi|roi|gọi anh|gọi tôi)\b", m_bn.group(1), maxsplit=1, flags=re.IGNORECASE)[0]
            cand = _clean_name_str(cand, "")
            if cand:
                meta["bot_name"] = cand

    if not meta.get("owner_name") and u_txt:
        m_on = re.search(
            r"(?:gọi|xưng hô với)\s+(?:anh|tôi|tao|mình|chị|em|chủ nhân)\s*(?:là|thành)\s+([^\.,!?;]+)",
            u_txt,
            re.IGNORECASE,
        )
        if m_on:
            cand = re.split(r"\b(?:nhé|nhe|nha|đi|di|nhớ|nho)\b", m_on.group(1), maxsplit=1, flags=re.IGNORECASE)[0]
            cand = _clean_name_str(cand, "")
            if cand:
                meta["owner_name"] = cand

    if not meta.get("style") and u_low:
        if any(p in u_low for p in ("giọng miền nam", "nói giọng nam bộ", "giọng sài gòn", "bắt chước miền nam")):
            meta["style"] = "southern"
        elif any(p in u_low for p in ("giọng hà nội", "giọng miền bắc")):
            meta["style"] = "northern"
        elif any(p in u_low for p in ("giọng mc", "nói như mc", "giọng hoạt náo")):
            meta["style"] = "mc"
        elif any(p in u_low for p in ("giọng trẻ con", "giọng em bé", "giả giọng bé")):
            meta["style"] = "kid"
        elif any(p in u_low for p in ("nói thì thầm", "giọng thì thầm", "nói nhỏ nhẹ")):
            meta["style"] = "whisper"
        elif any(p in u_low for p in ("giọng kể chuyện", "kể chuyện cổ tích")):
            meta["style"] = "story"
        elif any(p in u_low for p in ("giọng cà khịa", "giọng lầy")):
            meta["style"] = "roast"
        elif any(p in u_low for p in ("giọng robot", "giả giọng robot")):
            meta["style"] = "robot"

    if not meta.get("mimic") and u_low:
        if any(p in u_low for p in ("tắt nhại", "dừng nhại", "thôi nhại", "đừng nhại", "ngừng nhại", "stop mimic")):
            meta["mimic"] = "off"
        elif any(p in u_low for p in ("nhại giống hệt", "nhại y hệt", "nhại đúng giọng")):
            meta["mimic"] = "exact"
        elif any(p in u_low for p in ("nhại giọng robot", "nhại kiểu robot")):
            meta["mimic"] = "robot"
        elif any(p in u_low for p in ("nhại giọng trầm", "nhại trầm")):
            meta["mimic"] = "deep"
        elif any(p in u_low for p in ("nhại lại giọng", "nhại giọng anh", "nhại theo anh", "bật nhại giọng", "nhại theo lời")):
            meta["mimic"] = "cute"

    if not meta.get("think") and u_low:
        if any(p in u_low for p in ("chế độ chuyên gia", "phân tích sâu", "bật phản biện", "expert mode")):
            meta["think"] = "expert"
        elif any(p in u_low for p in ("chế độ trả lời nhanh", "trả lời siêu tốc", "fast mode")):
            meta["think"] = "fast"
        elif any(p in u_low for p in ("chế độ thông minh", "smart mode", "tự thích ứng")):
            meta["think"] = "smart"
        if meta.get("style") and not meta.get("voice"):
            cfg_cur = load_config()
            if cfg_cur.get("tts_provider") != "gemini":
                meta["voice"] = "aoede" if meta["style"] in ("southern", "northern", "whisper", "story", "kid") else "puck"


infer_stop_music_intent = infer_command_fallbacks


def parse_stream_meta(header_line: str) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "emotion": "happy",
        "lang": "vi",
        "action": "",
        "action_dir": 1,
        "steps": 0,
        "music": "",
        "volume": -1,
        "volume_delta": 0,
        "brightness": -1,
        "brightness_delta": 0,
        "hud": "",
        "pomo": "",
        "sleep": "",
        "auto_dance": "",
        "voice": "",
        "style": "",
        "alarm": "",
        "alarm_tone": "",
        "bot_name": "",
        "owner_name": "",
        "walkie": "",
        "walkie_msg": "",
        "think": "",
        "mimic": "",
        "u": "",
        "end_chat": False,
        "ignore": False,
    }
    raw = header_line.strip()
    if "IGNORE" in raw.upper():
        meta["ignore"] = True
        return meta
    m = re.search(r"\[([^\]]+)\]", raw)
    body = m.group(1) if m else raw
    keys_pat = "emo|lang|act|dir|steps|music|vol|bright|hud|pomo|sleep|dance|voice|style|alarm|tone|botname|owner|walkie|wmsg|think|mimic|u|end"
    kv_re = re.compile(
        rf"\b({keys_pat})\s*=\s*([^\]]+?)"
        rf"(?=\s+\b(?:{keys_pat})\s*=|$)",
        re.IGNORECASE,
    )
    raw_act = ""
    explicit_dir: int | None = None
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
            raw_act = val
        elif k == "dir":
            try:
                d_int = int(val)
                explicit_dir = -1 if d_int < 0 else 1
            except ValueError:
                dv = val.lower()
                if dv in ("bwd", "back", "backward", "right", "lui", "phai", "lùi", "phải"):
                    explicit_dir = -1
                else:
                    explicit_dir = 1
        elif k == "steps":
            try:
                meta["steps"] = max(1, min(10, int(val)))
            except ValueError:
                pass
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
        elif k == "bright":
            try:
                if val.startswith("+") or val.startswith("-"):
                    meta["brightness_delta"] = int(val)
                else:
                    meta["brightness"] = max(10, min(100, int(val)))
            except ValueError:
                pass
        elif k == "hud":
            hv = val.lower()
            if hv in ("face", "0", "emo", "home"):
                meta["hud"] = "face"
            elif hv in ("clock", "weather", "1", "time"):
                meta["hud"] = "clock"
            elif hv in ("pomo", "pomodoro", "2"):
                meta["hud"] = "pomo"
        elif k == "pomo":
            pv = val.lower().strip()
            if pv in ("start", "pause", "reset") or pv.startswith("start:") or pv.startswith("min:"):
                meta["pomo"] = pv
        elif k == "sleep":
            sv = val.lower().strip()
            if sv in ("on", "off", "1", "0", "true", "false"):
                meta["sleep"] = "on" if sv in ("on", "1", "true") else "off"
        elif k == "dance":
            dv = val.lower()
            if dv in ("on", "off"):
                meta["auto_dance"] = dv
        elif k == "voice":
            vv = normalize_voice_cmd(val)
            if vv:
                meta["voice"] = vv
        elif k == "style":
            st_v = normalize_style_cmd(val)
            if st_v:
                meta["style"] = st_v
        elif k == "alarm":
            meta["alarm"] = val.lower().strip()
        elif k == "tone":
            tv = val.lower().strip()
            if tv in VALID_ALARM_TONES:
                meta["alarm_tone"] = tv
        elif k == "botname":
            bn = _clean_name_str(val, "")
            if bn:
                meta["bot_name"] = bn
        elif k == "owner":
            on = _clean_name_str(val, "")
            if on:
                meta["owner_name"] = on
        elif k == "walkie":
            meta["walkie"] = val.lower().strip()
        elif k == "wmsg":
            meta["walkie_msg"] = val.strip()[:220]
        elif k == "think":
            tv = val.lower().strip()
            if tv in ("fast", "smart", "expert"):
                meta["think"] = tv
        elif k == "mimic":
            mv = val.lower().strip()
            if mv in ("off", "cute", "exact", "robot", "deep"):
                meta["mimic"] = mv
            elif mv in ("on", "1", "true"):
                meta["mimic"] = "cute"
        elif k == "u":
            meta["u"] = val.strip()[:160]
        elif k == "end":
            meta["end_chat"] = val.lower() in ("1", "true", "yes")
    if raw_act:
        act_name, act_dir = normalize_action_cmd(raw_act, explicit_dir if explicit_dir is not None else 1)
        if act_name:
            meta["action"] = act_name
            meta["action_dir"] = explicit_dir if explicit_dir is not None else act_dir
    elif explicit_dir is not None:
        meta["action_dir"] = explicit_dir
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
    for turn in history[-6:]:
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
                {"text": "Đáp ngay, ngắn gọn."},
            ],
        }
    )

    think_mode = str(cfg.get("think_mode", "smart") or "smart").lower()
    max_tok = 640 if think_mode == "expert" else (160 if think_mode == "fast" else 460)
    think_lvl = "low" if think_mode == "expert" else "minimal"
    payload = {
        "systemInstruction": {"parts": [{"text": build_stream_sys_prompt(cfg)}]},
        "contents": contents,
        "generationConfig": {
            "temperature": 0.48 if think_mode == "expert" else 0.52,
            "maxOutputTokens": max_tok,
            "thinkingConfig": {"thinkingLevel": think_lvl},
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
            is_first = not full_reply_parts
            min_len = 4 if is_first else 14
            max_len = 26 if is_first else 55
            m = re.search(r"([.!?;,\n])(?:\s+|$)", clause_buf)
            if m and m.end() >= min_len:
                piece = _clean_spoken(clause_buf[: m.end()])
                clause_buf = clause_buf[m.end() :]
                if piece:
                    full_reply_parts.append(piece)
                    await on_clause(piece)
            elif len(clause_buf) >= max_len:
                min_cut = 12 if is_first else 22
                cut = clause_buf.rfind(" ", min_cut, max_len)
                if cut < 0:
                    cut = max_len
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
                                meta = parse_stream_meta("[emo=happy lang=vi]")
                                await on_meta(meta)
                                clause_buf += header_buf
                                header_buf = ""
                                await _flush_clauses(force=False)
                        else:
                            clause_buf += tok
                            await _flush_clauses(force=False)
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


def _resolve_style_prompt(cfg: dict[str, Any]) -> str:
    st_k = str(cfg.get("voice_style", "natural") or "natural").lower().strip()
    custom = str(cfg.get("voice_style_custom", "") or "").strip()
    if st_k == "custom" and custom:
        return custom
    if st_k in VOICE_STYLES and VOICE_STYLES[st_k][1]:
        return VOICE_STYLES[st_k][1]
    if custom:
        return custom
    return VOICE_STYLES["natural"][1]


async def synthesize_gemini_tts_pcm(
    session: aiohttp.ClientSession,
    cfg: dict[str, Any],
    text: str,
) -> tuple[np.ndarray | None, str]:
    api_key = cfg.get("gemini_api_key", "").strip()
    if not api_key or "FakeKey" in api_key:
        return None, ""
    raw_model = str(cfg.get("gemini_tts_model", "gemini-3.8-flash-tts") or "").strip()
    if not raw_model or raw_model == "gemini-3.8-flash-lite-tts":
        raw_model = "gemini-3.8-flash-tts"
    candidates = [raw_model]
    for fb in ("gemini-3.8-flash-tts", "gemini-2.5-flash-preview-tts", "gemini-3.1-flash-tts-preview"):
        if fb not in candidates:
            candidates.append(fb)
    voice = cfg.get("gemini_tts_voice", "Puck")
    style_prompt = _resolve_style_prompt(cfg)
    spoken_in = f"[{style_prompt}] {text}" if style_prompt else text
    payload = {
        "contents": [{"parts": [{"text": spoken_in}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}
            },
        },
    }
    for model in candidates:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        try:
            async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=9.0)) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    log.warning("Gemini TTS %s HTTP %d: %s", model, resp.status, body[:180])
                    continue
                data = await resp.json()
            parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
            part = next((p.get("inlineData") for p in parts if isinstance(p, dict) and p.get("inlineData")), None)
            if not part or not part.get("data"):
                continue
            raw = base64.b64decode(part["data"])
            mime = str(part.get("mimeType", "audio/L16;rate=24000")).lower()
            if "l16" in mime or "pcm" in mime:
                arr = np.frombuffer(raw, dtype=np.int16).copy()
            else:
                arr = await asyncio.to_thread(decode_audio_bytes_to_pcm, raw, 24000)
            if arr.size > 0:
                return arr, model
        except Exception as exc:
            log.warning("Gemini TTS %s failed (%s)", model, exc)
            continue
    return None, ""


async def synthesize_external_tts_pcm(
    session: aiohttp.ClientSession,
    cfg: dict[str, Any],
    text: str,
) -> tuple[np.ndarray | None, str]:
    ext = cfg.get("external_tts")
    if not isinstance(ext, dict):
        return None, ""
    provider = str(ext.get("provider", "elevenlabs") or "elevenlabs").lower().strip()
    api_key = str(ext.get("api_key", "") or "").strip()
    voice_id = str(ext.get("voice_id", "") or "").strip()
    url_cfg = str(ext.get("url", "") or "").strip()
    model = str(ext.get("model", "") or "").strip()
    try:
        if provider == "elevenlabs":
            if not api_key or not voice_id:
                return None, ""
            el_url = f"https://api.elevenlabs.io/v1/text-to-speech/{urllib.parse.quote(voice_id)}?output_format=mp3_22050_32"
            el_body = {
                "text": text,
                "model_id": model or "eleven_flash_v2_5",
                "voice_settings": {"stability": 0.45, "similarity_boost": 0.78},
            }
            hdrs = {"xi-api-key": api_key, "Content-Type": "application/json", "Accept": "audio/mpeg"}
            async with session.post(el_url, json=el_body, headers=hdrs, timeout=aiohttp.ClientTimeout(total=10.0)) as resp:
                if resp.status != 200:
                    log.warning("ElevenLabs TTS HTTP %d: %s", resp.status, (await resp.text())[:180])
                    return None, ""
                raw_audio = await resp.read()
            arr = await asyncio.to_thread(decode_audio_bytes_to_pcm, raw_audio, 24000)
            if arr.size > 0:
                return arr, "elevenlabs"
            return None, ""
        if not url_cfg:
            return None, ""
        hdrs = {"Content-Type": "application/json"}
        if api_key:
            hdrs["Authorization"] = f"Bearer {api_key}"
        body = {
            "model": model or "tts-1",
            "voice": voice_id or "alloy",
            "input": text,
            "response_format": "mp3",
        }
        async with session.post(url_cfg, json=body, headers=hdrs, timeout=aiohttp.ClientTimeout(total=10.0)) as resp:
            if resp.status != 200:
                log.warning("Custom External TTS HTTP %d: %s", resp.status, (await resp.text())[:180])
                return None, ""
            raw_audio = await resp.read()
        arr = await asyncio.to_thread(decode_audio_bytes_to_pcm, raw_audio, 24000)
        if arr.size > 0:
            return arr, "external_custom"
    except Exception as exc:
        log.warning("External TTS (%s) failed: %s", provider, exc)
    return None, ""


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
        raw_mp3 = await asyncio.wait_for(_run(), timeout=3.8)
        if not raw_mp3:
            EDGE_CIRCUIT_OPEN_UNTIL = time.time() + 60.0
            return None
        return await asyncio.to_thread(decode_audio_bytes_to_pcm, raw_mp3, 24000)
    except Exception as exc:
        EDGE_CIRCUIT_OPEN_UNTIL = time.time() + 60.0
        log.warning("Edge-TTS failed/timed out (%s) -> circuit open 60s, using instant fallback", exc)
        return None


async def synthesize_speech_pcm(
    session: aiohttp.ClientSession,
    cfg: dict[str, Any],
    text: str,
    lang: str,
) -> np.ndarray:
    global LAST_TTS_ENGINE
    provider = cfg.get("tts_provider", "gtts").lower()
    pitch_ratio = float(cfg.get("pitch_ratio", 1.0))
    pcm: np.ndarray | None = None
    engine = "gtts"
    if provider == "external":
        pcm, engine = await synthesize_external_tts_pcm(session, cfg, text)
        if pcm is None or pcm.size == 0:
            pcm, engine = await synthesize_gemini_tts_pcm(session, cfg, text)
    elif provider == "gemini":
        pcm, engine = await synthesize_gemini_tts_pcm(session, cfg, text)
        if pcm is None or pcm.size == 0:
            v = str(cfg.get("gemini_tts_voice", "")).lower()
            pitch_ratio = 0.82 if v in ("puck", "charon", "fenrir") else 1.0
    elif provider == "edge":
        pcm = await synthesize_edge_tts_pcm(cfg, text, lang)
        if pcm is not None and pcm.size > 0:
            engine = str(cfg.get("edge_voice_vi", "edge"))
        else:
            if "NamMinh" in str(cfg.get("edge_voice_vi", "")):
                pitch_ratio = 0.82
    if pcm is None or pcm.size == 0:
        pcm = await synthesize_gtts_pcm(session, text, lang)
        engine = "gtts"
    if pcm is None or pcm.size == 0:
        return np.zeros(0, dtype=np.int16)
    LAST_TTS_ENGINE = engine
    pcm = await asyncio.to_thread(apply_voice_dsp_pcm, pcm, pitch_ratio, 24000)
    return trim_silence_pcm(pcm, 24000)


async def synthesize_voice_preview_pcm(
    session: aiohttp.ClientSession,
    cfg: dict[str, Any] | None = None,
    custom_text: str = "",
) -> tuple[np.ndarray, str, str]:
    c = cfg if isinstance(cfg, dict) else load_config()
    bot_name, owner_name = get_identity(c)
    cur = c.get("voice_preset", "turbo")
    label = VOICE_PRESETS.get(cur, {}).get("label", cur).split("(")[0].strip()
    st_k = str(c.get("voice_style", "natural") or "natural")
    style_lbl = VOICE_STYLES.get(st_k, ("", ""))[0] if st_k != "natural" else ""
    if custom_text:
        sample = custom_text
    elif c.get("tts_provider") == "gemini" and style_lbl and st_k != "custom":
        sample = f"Chào {owner_name}, em {bot_name} đã đổi sang giọng {label} phong cách {style_lbl} rồi nhé!"
    else:
        sample = f"Chào {owner_name}, em {bot_name} đã đổi sang giọng {label} rồi nhé!"
    pcm = await synthesize_speech_pcm(session, c, sample, "vi")
    return pcm, LAST_TTS_ENGINE, sample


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


async def handle_health(request: web.Request) -> web.Response:
    cfg = load_config()
    bot_name, owner_name = get_identity(cfg)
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
            "voice_preset": cfg.get("voice_preset", "turbo"),
            "voice_style": cfg.get("voice_style", "natural"),
            "bot_name": bot_name,
            "owner_name": owner_name,
            "tts_provider": cfg["tts_provider"],
            "edge_voice_vi": cfg.get("edge_voice_vi", "vi-VN-HoaiMyNeural"),
            "gemini_tts_voice": cfg["gemini_tts_voice"],
            "last_tts_engine": LAST_TTS_ENGINE,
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
    cfg = load_config()
    bot_name, owner_name = get_identity(cfg)
    cur = cfg.get("voice_preset", "turbo")
    if cur == "hoaimy":
        cur = "turbo"
    elif cur == "namminh":
        cur = "nam"
    return {
        "type": "brain_status",
        "current": cur,
        "voice_style": cfg.get("voice_style", "natural"),
        "voice_style_custom": cfg.get("voice_style_custom", ""),
        "bot_name": bot_name,
        "owner_name": owner_name,
        "external_tts": _public_external_tts_view(cfg.get("external_tts")),
        "mic_state": MIC_STATE["state"],
        "mic_updated_at": round(MIC_STATE["updated_at"], 2),
        "presets": [
            {"id": k, "label": VOICE_PRESETS[k]["label"], "provider": VOICE_PRESETS[k]["tts_provider"]}
            for k in PUBLIC_VOICE_KEYS
        ],
        "styles": [
            {"id": k, "label": v[0]}
            for k, v in VOICE_STYLES.items()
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
            "voice_style": st["voice_style"],
            "voice_style_custom": st["voice_style_custom"],
            "bot_name": st["bot_name"],
            "owner_name": st["owner_name"],
            "external_tts": st["external_tts"],
            "presets": st["presets"],
            "styles": st["styles"],
        },
        headers=_brain_cors(),
    )


async def handle_voice_post(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad_json"}, status=400, headers=_brain_cors())
    preset = body.get("preset")
    voice_style = body.get("voice_style") if "voice_style" in body else body.get("style")
    voice_style_custom = body.get("voice_style_custom") if "voice_style_custom" in body else None
    external_tts = body.get("external_tts") if isinstance(body.get("external_tts"), dict) else None
    updated = apply_voice_preset(
        preset_id=str(preset) if preset is not None and str(preset).strip() else None,
        voice_style=str(voice_style) if voice_style is not None else None,
        voice_style_custom=str(voice_style_custom) if voice_style_custom is not None else None,
        external_tts=external_tts,
    )
    if not updated:
        return web.json_response({"ok": False, "error": "unknown_preset"}, status=400, headers=_brain_cors())
    cur = updated.get("voice_preset", "turbo")
    label = VOICE_PRESETS.get(cur, {}).get("label", cur)
    bot_name, owner_name = get_identity(updated)
    if ACTIVE_VOICE_PREVIEW_CB is not None and body.get("preview", True):
        try:
            asyncio.create_task(
                ACTIVE_VOICE_PREVIEW_CB(
                    f"Chào {owner_name}, em {bot_name} đã đổi sang giọng {label.split('(')[0].strip()} rồi nhé!"
                )
            )
        except Exception:
            pass
    asyncio.create_task(_push_brain_status_to_cloud())
    return web.json_response(
        {
            "ok": True,
            "current": cur,
            "label": label,
            "voice_style": updated.get("voice_style", "natural"),
            "voice_style_custom": updated.get("voice_style_custom", ""),
            "external_tts": _public_external_tts_view(updated.get("external_tts")),
            "bot_name": bot_name,
            "owner_name": owner_name,
        },
        headers=_brain_cors(),
    )


async def handle_identity_get(_request: web.Request) -> web.Response:
    bot_name, owner_name = get_identity()
    return web.json_response(
        {"ok": True, "bot_name": bot_name, "owner_name": owner_name},
        headers=_brain_cors(),
    )


async def handle_identity_post(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad_json"}, status=400, headers=_brain_cors())
    b_in = body.get("bot_name") if "bot_name" in body else None
    o_in = body.get("owner_name") if "owner_name" in body else None
    updated = apply_identity(
        bot_name=str(b_in) if b_in is not None else None,
        owner_name=str(o_in) if o_in is not None else None,
    )
    bot_name, owner_name = get_identity(updated)
    if ACTIVE_VOICE_PREVIEW_CB is not None and body.get("preview", False):
        try:
            asyncio.create_task(
                ACTIVE_VOICE_PREVIEW_CB(f"Chào {owner_name}, từ giờ em tên là {bot_name} nhé!")
            )
        except Exception:
            pass
    asyncio.create_task(_push_brain_status_to_cloud())
    return web.json_response(
        {"ok": True, "bot_name": bot_name, "owner_name": owner_name},
        headers=_brain_cors(),
    )


LAST_OTA_BY_IP: dict[str, float] = {}
EMBEDDED_IN_CLOUD: bool = False
CLOUD_DISPATCH_HOOK: Any = None
CLOUD_STATUS_HOOK: Any = None
WALKIE_INBOX_HOOK: Any = None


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
    action_dir: int = 1,
    steps: int = 0,
    brightness: int = -1,
    brightness_delta: int = 0,
    hud: str = "",
    pomo: str = "",
    sleep: str = "",
) -> None:
    if not robot_ip and CLOUD_DISPATCH_HOOK is None:
        return
    try:
        st_cache: dict[str, Any] | None = None

        async def _get_status() -> dict[str, Any]:
            nonlocal st_cache
            if st_cache is not None:
                return st_cache
            if CLOUD_STATUS_HOOK is not None:
                st_cache = CLOUD_STATUS_HOOK() or {}
                return st_cache
            if robot_ip:
                async with session.get(f"http://{robot_ip}/api/status", timeout=aiohttp.ClientTimeout(total=3)) as sr:
                    if sr.status == 200:
                        st_cache = await sr.json()
                        return st_cache
            st_cache = {}
            return st_cache

        soul_patch: dict[str, Any] = {}
        if volume >= 0:
            soul_patch["volume"] = max(0, min(100, volume))
        elif volume_delta != 0:
            st = await _get_status()
            cur_v = int(st.get("volume", 50))
            soul_patch["volume"] = max(0, min(100, cur_v + volume_delta))
        if brightness >= 0:
            soul_patch["brightness"] = max(10, min(100, brightness))
        elif brightness_delta != 0:
            st = await _get_status()
            cur_b = int(st.get("brightness", 50))
            soul_patch["brightness"] = max(10, min(100, cur_b + brightness_delta))
        if hud == "face":
            soul_patch["display_mode"] = 0
        elif hud == "clock":
            soul_patch["display_mode"] = 1
        elif hud == "pomo":
            soul_patch["display_mode"] = 2
        if sleep == "on":
            soul_patch["sleep_mode"] = True
        elif sleep == "off":
            soul_patch["sleep_mode"] = False
        if auto_dance == "off":
            soul_patch["auto_dance"] = False
            action = "stop"
        elif auto_dance == "on":
            soul_patch["auto_dance"] = True
        if soul_patch:
            await _post_robot_api(session, robot_ip, "/api/soul", soul_patch, timeout_s=3.0)
        if pomo:
            pomo_body: dict[str, Any] = {}
            if pomo.startswith("start:"):
                try:
                    pomo_body["work_min"] = max(1, min(90, int(pomo.split(":", 1)[1])))
                except ValueError:
                    pass
                pomo_body["command"] = "start"
            elif pomo.startswith("min:"):
                try:
                    pomo_body["work_min"] = max(1, min(90, int(pomo.split(":", 1)[1])))
                except ValueError:
                    pass
                pomo_body["command"] = "reset"
            elif pomo in ("start", "pause", "reset"):
                pomo_body["command"] = pomo
            if pomo_body:
                await _post_robot_api(session, robot_ip, "/api/pomodoro", pomo_body, timeout_s=3.0)
        if action:
            act_dir = -1 if action_dir < 0 else 1
            if action in ("walk", "turn"):
                act_steps = steps if steps > 0 else 3
                act_speed = 950
                act_amt = 22
            elif action in ("wave", "hand_wave", "home", "sit", "stop", "hands_up", "hands_down", "sleep_pose"):
                act_steps = 1
                act_speed = 700
                act_amt = 0
            else:
                act_steps = steps if steps > 0 else 3
                act_speed = 640
                act_amt = 22
            await _post_robot_api(
                session, robot_ip, "/api/action",
                {"action": action, "steps": act_steps, "speed": act_speed, "direction": act_dir, "amount": act_amt},
                timeout_s=3.0,
            )
        if music == "__stop__":
            await _post_robot_api(session, robot_ip, "/api/music", {"action": "stop"}, timeout_s=4.0)
            await _post_robot_api(session, robot_ip, "/api/soul", {"display_mode": 0}, timeout_s=3.0)
            await _post_robot_api(session, robot_ip, "/api/emotion", {"emotion": "neutral"}, timeout_s=3.0)
        elif music == "__pause__":
            await _post_robot_api(session, robot_ip, "/api/music", {"action": "pause"}, timeout_s=3.0)
        elif music == "__resume__":
            await _post_robot_api(session, robot_ip, "/api/music", {"action": "resume"}, timeout_s=3.0)
        elif music.startswith("__seek__:"):
            s_arg = music.split(":", 1)[1].strip()
            try:
                if s_arg.startswith("+") or s_arg.startswith("-"):
                    await _post_robot_api(session, robot_ip, "/api/music", {"action": "seek_rel", "delta": int(s_arg)}, timeout_s=3.0)
                else:
                    await _post_robot_api(session, robot_ip, "/api/music", {"action": "seek", "sec": max(0, int(s_arg))}, timeout_s=3.0)
            except ValueError:
                pass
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
    cfg_now = load_config()
    t0 = time.time()
    abort_ev = asyncio.Event()

    async def _on_meta(m: dict[str, Any]) -> None:
        if m.get("bot_name") or m.get("owner_name"):
            apply_identity(bot_name=m.get("bot_name") or None, owner_name=m.get("owner_name") or None)
        req_v = m.get("voice", "")
        req_st = m.get("style", "")
        if req_v or req_st:
            apply_voice_preset(preset_id=req_v or None, voice_style=req_st or None)

    async def _on_clause(_c: str) -> None:
        return

    meta, full_reply, ttft = await stream_gemini_audio_brain(
        session, cfg_now, wav_bytes, REMOTE_AI_HISTORY, _on_meta, _on_clause, abort_ev
    )
    if meta.get("ignore") or not full_reply.strip():
        return {"ok": False, "error": "no_speech", "reply_text": "", "pcm24": b""}

    infer_command_fallbacks(meta, full_reply)
    if meta.get("bot_name") or meta.get("owner_name"):
        apply_identity(bot_name=meta.get("bot_name") or None, owner_name=meta.get("owner_name") or None)
    if meta.get("voice") or meta.get("style"):
        apply_voice_preset(preset_id=meta.get("voice") or None, voice_style=meta.get("style") or None)

    cfg_now = load_config()
    bot_name, owner_name = get_identity(cfg_now)
    eff_action = meta.get("action", "")
    if not eff_action and meta.get("emotion") in EMOTION_AUTO_ACTION and not meta.get("music"):
        eff_action = EMOTION_AUTO_ACTION[meta["emotion"]]

    u_note = meta.get("u") or "(remote phone voice)"
    REMOTE_AI_HISTORY.append({"role": "user", "text": u_note})
    REMOTE_AI_HISTORY.append({"role": "model", "text": full_reply})
    del REMOTE_AI_HISTORY[:-12]

    pcm_arr = await synthesize_speech_pcm(session, cfg_now, full_reply, meta.get("lang", "vi"))
    pcm_bytes = pcm_arr.astype(np.int16).tobytes() if pcm_arr.size > 0 else b""
    log.info(
        "REMOTE AI VOICE turn %.2fs (TTFT=%.2fs) [%s/%s/%s] u='%s' -> '%s' (act=%s dir=%s music=%s hud=%s pomo=%s)",
        time.time() - t0,
        ttft,
        meta.get("emotion", "happy"),
        cfg_now.get("voice_preset", "turbo"),
        LAST_TTS_ENGINE,
        u_note[:50],
        full_reply[:80],
        eff_action,
        meta.get("action_dir", 1),
        meta.get("music", ""),
        meta.get("hud", ""),
        meta.get("pomo", ""),
    )
    return {
        "ok": True,
        "said": meta.get("u", ""),
        "reply_text": full_reply,
        "emotion": meta.get("emotion", "happy"),
        "lang": meta.get("lang", "vi"),
        "action": eff_action,
        "action_dir": meta.get("action_dir", 1),
        "steps": meta.get("steps", 0),
        "music": meta.get("music", ""),
        "volume": meta.get("volume", -1),
        "volume_delta": meta.get("volume_delta", 0),
        "brightness": meta.get("brightness", -1),
        "brightness_delta": meta.get("brightness_delta", 0),
        "hud": meta.get("hud", ""),
        "pomo": meta.get("pomo", ""),
        "sleep": meta.get("sleep", ""),
        "auto_dance": meta.get("auto_dance", ""),
        "alarm": meta.get("alarm", ""),
        "alarm_tone": meta.get("alarm_tone", ""),
        "voice": cfg_now.get("voice_preset", "turbo"),
        "voice_style": cfg_now.get("voice_style", "natural"),
        "engine_used": LAST_TTS_ENGINE,
        "bot_name": bot_name,
        "owner_name": owner_name,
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

    just_booted = (time.time() - LAST_OTA_BY_IP.get(robot_ip, 0.0)) < 25.0
    if just_booted:
        LAST_OTA_BY_IP[robot_ip] = 0.0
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
        bot_name, owner_name = get_identity(cfg_now)
        greet = f"Chào {owner_name}, em {bot_name} lên sóng rồi đây! {owner_name} cứ nói thẳng luôn không cần bấm nút nhé!"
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

        # 1. Studio Mic Voice Isolation & Denoising (~4ms pure NumPy) + save clean sample for mimicry/cloning
        global LAST_OWNER_VOICE_PCM
        clean_pcm = await asyncio.to_thread(isolate_mic_voice_pcm, raw_pcm, 16000)
        trimmed_pcm = trim_silence_pcm(clean_pcm, 16000, thresh=180)
        if trimmed_pcm.size < 2400:
            trimmed_pcm = clean_pcm
        if trimmed_pcm.size >= 4000:
            LAST_OWNER_VOICE_PCM = trimmed_pcm.copy()

        # 2. Real-Time Voice Mimicry / Parrot Mode ("nhại lại giọng anh" in ~0.25s!)
        cur_mimic = str(cfg_now.get("mimic_mode", "off") or "off").lower()
        if cur_mimic != "off" and trimmed_pcm.size >= 3200:
            mimic_pcm24 = await asyncio.to_thread(transform_mimic_voice_pcm, trimmed_pcm, cur_mimic, 24000)
            if mimic_pcm24.size > 0 and not abort_event.is_set() and not ws.closed:
                frames = await asyncio.to_thread(encode_pcm_to_opus_frames, mimic_pcm24, 24000, 60, 32000)
                if frames:
                    _set_mic_state("speaking", session_id)
                    await send_json({"type": "llm", "emotion": "laughing", "text": f"🦜 Nhại giọng ({cur_mimic})"})
                    await send_json({"type": "tts", "state": "start"})
                    for idx_f, fr in enumerate(frames):
                        if abort_event.is_set() or ws.closed:
                            break
                        await ws.send_bytes(fr)
                        if idx_f >= 6:
                            await asyncio.sleep(0.056)
                    await send_json({"type": "tts", "state": "stop"})
                    log.info("MIMIC playback (%s) %.2fs -> %d frames", cur_mimic, time.time() - t0, len(frames))
                    # Quick background check so anh Phong can say "tắt nhại giọng" by voice to exit!
                    wav_chk = await asyncio.to_thread(pcm16_to_wav_bytes, trimmed_pcm, 16000)
                    api_key = cfg_now.get("gemini_api_key", "").strip()
                    if api_key and "FakeKey" not in api_key:
                        try:
                            chk_url = f"https://generativelanguage.googleapis.com/v1beta/models/{cfg_now.get('llm_model', 'gemini-3.1-flash-lite')}:generateContent?key={api_key}"
                            chk_payload = {
                                "contents": [{"role": "user", "parts": [
                                    {"inlineData": {"mimeType": "audio/wav", "data": base64.b64encode(wav_chk).decode("ascii")}},
                                    {"text": "Người nói có yêu cầu TẮT/DỪNG chế độ nhại giọng không? Chỉ trả lời YES hoặc NO."},
                                ]}],
                                "generationConfig": {"maxOutputTokens": 6, "temperature": 0.0, "thinkingConfig": {"thinkingLevel": "minimal"}},
                            }
                            async with http_session.post(chk_url, json=chk_payload, timeout=aiohttp.ClientTimeout(total=3.0)) as cr:
                                if cr.status == 200:
                                    cj = await cr.json()
                                    ct = str((cj.get("candidates") or [{}])[0].get("content", {}).get("parts", [{}])[0].get("text", "")).upper()
                                    if "YES" in ct:
                                        apply_brain_mode(mimic_mode="off")
                                        log.info("Voice command exited mimic_mode -> off")
                        except Exception:
                            pass
                    pcm_chunks = []
                    speech_detected = False
                    speech_frames = 0
                    silence_frames = 0
                    idle_frames = 0
                    listening = True
                    _set_mic_state("listening", session_id)
                    return

        wav_bytes = await asyncio.to_thread(pcm16_to_wav_bytes, trimmed_pcm, 16000)

        clause_q: asyncio.Queue[tuple[str, asyncio.Task] | None] = asyncio.Queue()
        opus_q: asyncio.Queue[tuple[str, list[bytes]] | None] = asyncio.Queue()
        meta_holder: dict[str, Any] = {"lang": "vi", "emotion": "happy"}
        tts_started = False
        ttfa_sec = 0.0
        use_single_tts = cfg_now.get("tts_provider", "gtts").lower() in ("gemini", "external")
        buffered_clauses: list[str] = []
        tts_prefetch_tasks: list[asyncio.Task] = []

        def _spawn_clause_tts(text_piece: str) -> asyncio.Task:
            lang_now = meta_holder.get("lang", "vi")
            task = asyncio.create_task(
                synthesize_speech_pcm(http_session, cfg_now, text_piece, lang_now)
            )
            tts_prefetch_tasks.append(task)
            return task

        async def on_meta(m: dict[str, Any]) -> None:
            nonlocal cfg_now, use_single_tts
            meta_holder.clear()
            meta_holder.update(m)
            if m.get("ignore") or abort_event.is_set() or ws.closed:
                return
            if m.get("bot_name") or m.get("owner_name"):
                cfg_now = apply_identity(
                    bot_name=m.get("bot_name") or None,
                    owner_name=m.get("owner_name") or None,
                )
            if m.get("think") or m.get("mimic"):
                cfg_now = apply_brain_mode(
                    think_mode=m.get("think") or None,
                    mimic_mode=m.get("mimic") or None,
                )
            req_voice = m.get("voice", "")
            req_style = m.get("style", "")
            if req_voice or req_style:
                updated = apply_voice_preset(
                    preset_id=req_voice or None,
                    voice_style=req_style or None,
                )
                if updated:
                    cfg_now = updated
                    use_single_tts = cfg_now.get("tts_provider", "gtts").lower() in ("gemini", "external")
            await send_json({"type": "llm", "emotion": m["emotion"], "text": ""})

        async def on_clause(clause: str) -> None:
            if abort_event.is_set() or ws.closed:
                return
            if use_single_tts:
                buffered_clauses.append(clause)
            else:
                # Start TTS synthesis immediately in parallel while earlier clauses are playing!
                await clause_q.put((clause, _spawn_clause_tts(clause)))

        async def tts_worker() -> None:
            enc = OpusStreamEncoder(sample_rate=24000, frame_ms=60, bitrate=32000)
            pushed_any = False
            try:
                while True:
                    item = await clause_q.get()
                    if item is None or abort_event.is_set() or ws.closed:
                        break
                    clause, tts_task = item
                    try:
                        pcm = await tts_task
                    except asyncio.CancelledError:
                        break
                    except Exception:
                        pcm = np.zeros(0, dtype=np.int16)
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
                for t in tts_prefetch_tasks:
                    if not t.done():
                        t.cancel()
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
                    if frame_idx >= 6:
                        await asyncio.sleep(0.056)

        t_tts_task = asyncio.create_task(tts_worker())
        t_spk_task = asyncio.create_task(speaker_worker())

        try:
            meta, full_reply, ttft_sec = await stream_gemini_audio_brain(
                http_session, cfg_now, wav_bytes, history, on_meta, on_clause, abort_event
            )
            if use_single_tts and buffered_clauses and not meta.get("ignore") and not abort_event.is_set():
                joined = " ".join(buffered_clauses)
                await clause_q.put((joined, _spawn_clause_tts(joined)))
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

        infer_command_fallbacks(meta, full_reply)
        if meta.get("bot_name") or meta.get("owner_name"):
            cfg_now = apply_identity(
                bot_name=meta.get("bot_name") or None,
                owner_name=meta.get("owner_name") or None,
            )
        if meta.get("think") or meta.get("mimic"):
            cfg_now = apply_brain_mode(
                think_mode=meta.get("think") or None,
                mimic_mode=meta.get("mimic") or None,
            )
        if meta.get("voice") or meta.get("style"):
            upd_v = apply_voice_preset(
                preset_id=meta.get("voice") or None,
                voice_style=meta.get("style") or None,
            )
            if upd_v:
                cfg_now = upd_v
        eff_action = meta.get("action", "")
        if not eff_action and meta.get("emotion") in EMOTION_AUTO_ACTION and not meta.get("music"):
            eff_action = EMOTION_AUTO_ACTION[meta["emotion"]]

        u_note = meta.get("u") or "(voice)"
        history.append({"role": "user", "text": u_note})
        history.append({"role": "model", "text": full_reply})

        log.info(
            "STREAM turn TTFT=%.2fs TTFA=%.2fs TOTAL=%.2fs [%s/%s/%s/%s] u='%s' -> '%s' (act=%s dir=%s music=%s hud=%s pomo=%s alarm=%s)",
            ttft_sec,
            ttfa_sec,
            time.time() - t0,
            meta.get("lang", "vi"),
            meta.get("emotion", "happy"),
            cfg_now.get("voice_preset", "turbo"),
            LAST_TTS_ENGINE,
            u_note[:50],
            full_reply,
            eff_action,
            meta.get("action_dir", 1),
            meta.get("music", ""),
            meta.get("hud", ""),
            meta.get("pomo", ""),
            meta.get("alarm", ""),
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
            or meta.get("brightness", -1) >= 0
            or meta.get("brightness_delta", 0) != 0
            or meta.get("hud")
            or meta.get("pomo")
            or meta.get("sleep")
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
                    action_dir=meta.get("action_dir", 1),
                    steps=meta.get("steps", 0),
                    brightness=meta.get("brightness", -1),
                    brightness_delta=meta.get("brightness_delta", 0),
                    hud=meta.get("hud", ""),
                    pomo=meta.get("pomo", ""),
                    sleep=meta.get("sleep", ""),
                )
            )

        if meta.get("end_chat") or (
            meta.get("music")
            and meta.get("music") not in ("__stop__", "__pause__", "__resume__")
            and not str(meta.get("music", "")).startswith("__seek__:")
        ):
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
        if full_pcm.size < 3200:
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
                onset_rms = max(360.0, noise_floor * 2.4 + 160.0) if (robot_hands_free and not music_paused) else max(250.0, noise_floor * 1.9 + 110.0)
                min_speech = 3
                if rms > onset_rms or (speech_detected and rms > onset_rms * 0.60):
                    pcm_chunks.append(pcm)
                    speech_detected = True
                    speech_frames += 1
                    silence_frames = 0
                    idle_frames = 0
                elif speech_detected:
                    pcm_chunks.append(pcm)
                    silence_frames += 1
                    # Ultra-snappy VAD end-of-speech: 300-360ms instead of 540-660ms
                    silence_limit = 6 if speech_frames < 12 else 5
                    if speech_frames >= min_speech and silence_frames >= silence_limit:
                        listening = False
                        flush_and_respond()
                else:
                    pcm_chunks.append(pcm)
                    if len(pcm_chunks) > 3:
                        pcm_chunks = pcm_chunks[-3:]
                    idle_frames += 1
                    if (music_paused or not robot_hands_free) and idle_frames >= 120:
                        listening = False
                        log.info("Idle silence timeout (7.2s) -> closing WS cleanly (music_paused=%s)", music_paused)
                        await ws.close()
                        break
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
                        if action == "set_identity":
                            updated = apply_identity(
                                bot_name=req.get("bot_name"),
                                owner_name=req.get("owner_name"),
                            )
                            bn, on = get_identity(updated)
                            await ws.send_str(
                                json.dumps(
                                    {"type": "ack", "id": cid, "ok": True, "bot_name": bn, "owner_name": on},
                                    ensure_ascii=False,
                                )
                            )
                            await ws.send_str(json.dumps(_build_public_brain_status(), ensure_ascii=False))
                            continue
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
                        updated = apply_voice_preset(
                            preset_id=preset or None,
                            voice_style=req.get("voice_style"),
                            voice_style_custom=req.get("voice_style_custom"),
                            external_tts=req.get("external_tts") if isinstance(req.get("external_tts"), dict) else None,
                        )
                        if not updated:
                            await ws.send_str(
                                json.dumps(
                                    {"type": "ack", "id": cid, "ok": False, "error": "unknown_preset"},
                                    ensure_ascii=False,
                                )
                            )
                            continue
                        cur = updated.get("voice_preset", "turbo")
                        label = VOICE_PRESETS.get(cur, {}).get("label", cur)
                        bn, on = get_identity(updated)
                        if ACTIVE_VOICE_PREVIEW_CB is not None and preview:
                            try:
                                asyncio.create_task(
                                    ACTIVE_VOICE_PREVIEW_CB(
                                        f"Chào {on}, em {bn} đã đổi sang giọng {label.split('(')[0].strip()} rồi nhé!"
                                    )
                                )
                            except Exception:
                                pass
                        await ws.send_str(
                            json.dumps(
                                {
                                    "type": "ack",
                                    "id": cid,
                                    "ok": True,
                                    "current": cur,
                                    "label": label,
                                    "voice_style": updated.get("voice_style", "natural"),
                                    "voice_style_custom": updated.get("voice_style_custom", ""),
                                    "external_tts": _public_external_tts_view(updated.get("external_tts")),
                                    "bot_name": bn,
                                    "owner_name": on,
                                },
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


WEATHER_TASK_KEY = web.AppKey("weather_task", asyncio.Task)


async def _weather_refresh_loop(session: aiohttp.ClientSession) -> None:
    while True:
        await refresh_live_weather_cache(session)
        await asyncio.sleep(900)


async def handle_knowledge_get(request: web.Request) -> web.Response:
    items = _load_knowledge()
    cfg = load_config()
    return web.json_response(
        {
            "ok": True,
            "items": items,
            "count": len(items),
            "think_mode": cfg.get("think_mode", "smart"),
            "mimic_mode": cfg.get("mimic_mode", "off"),
            "has_owner_sample": LAST_OWNER_VOICE_PCM.size >= 4000,
            "weather_cities": list(LIVE_WEATHER_CACHE.keys()),
            "weather_sample": LIVE_WEATHER_CACHE.get("Hà Nội"),
        },
        headers=_cors_headers(),
    )


async def handle_knowledge_post(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad_json"}, status=400, headers=_cors_headers())
    act = str(body.get("action", "add")).lower().strip()
    if act == "clear":
        clear_knowledge_items()
        return web.json_response({"ok": True, "count": 0, "items": []}, headers=_cors_headers())
    if act == "delete":
        ok = delete_knowledge_item(str(body.get("id", "")).strip())
        items = _load_knowledge()
        return web.json_response({"ok": ok, "count": len(items), "items": items}, headers=_cors_headers())
    content = str(body.get("content", "")).strip()
    if not content:
        return web.json_response({"ok": False, "error": "empty_content"}, status=400, headers=_cors_headers())
    item = add_knowledge_item(str(body.get("title", "")).strip(), content)
    items = _load_knowledge()
    return web.json_response({"ok": True, "item": item, "count": len(items), "items": items}, headers=_cors_headers())


async def handle_brain_mode_post(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad_json"}, status=400, headers=_cors_headers())
    updated = apply_brain_mode(
        think_mode=body.get("think_mode") if "think_mode" in body else None,
        mimic_mode=body.get("mimic_mode") if "mimic_mode" in body else None,
    )
    return web.json_response(
        {
            "ok": True,
            "think_mode": updated.get("think_mode", "smart"),
            "mimic_mode": updated.get("mimic_mode", "off"),
        },
        headers=_cors_headers(),
    )


async def handle_owner_sample_get(request: web.Request) -> web.Response:
    if LAST_OWNER_VOICE_PCM.size < 4000:
        return web.json_response({"ok": False, "error": "no_voice_sample_yet"}, status=404, headers=_cors_headers())
    wav_data = pcm16_to_wav_bytes(LAST_OWNER_VOICE_PCM, 16000)
    return web.Response(
        body=wav_data,
        content_type="audio/wav",
        headers={
            **_cors_headers(),
            "Content-Disposition": 'attachment; filename="otto_owner_clean_voice.wav"',
        },
    )


async def on_startup(app: web.Application) -> None:
    _load_knowledge()
    sess = aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(family=socket.AF_INET, keepalive_timeout=120, ttl_dns_cache=300)
    )
    app[HTTP_SESSION_KEY] = sess
    app[KEEPALIVE_TASK_KEY] = asyncio.create_task(_tls_keepalive_loop(sess))
    app[WEATHER_TASK_KEY] = asyncio.create_task(_weather_refresh_loop(sess))
    if not EMBEDDED_IN_CLOUD:
        app[BRAIN_RELAY_TASK_KEY] = asyncio.create_task(_cloud_brain_relay_loop(sess))


async def on_cleanup(app: web.Application) -> None:
    for key in (BRAIN_RELAY_TASK_KEY, KEEPALIVE_TASK_KEY, WEATHER_TASK_KEY):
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
    app.router.add_get("/identity", handle_identity_get)
    app.router.add_post("/identity", handle_identity_post)
    app.router.add_route("OPTIONS", "/identity", handle_brain_options)
    app.router.add_get("/knowledge", handle_knowledge_get)
    app.router.add_post("/knowledge", handle_knowledge_post)
    app.router.add_route("OPTIONS", "/knowledge", handle_brain_options)
    app.router.add_post("/mode", handle_brain_mode_post)
    app.router.add_route("OPTIONS", "/mode", handle_brain_options)
    app.router.add_get("/owner_sample.wav", handle_owner_sample_get)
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
