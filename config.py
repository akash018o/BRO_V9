"""
BRO_V9 / config.py
Core configuration, 5 switchable AI personas (JARVIS, ULTRON, VISION, BRO, CUSTOM),
Win32 native helpers, pynvml driver-level GPU telemetry, and persistent storage.
"""

from __future__ import annotations

import ast
import ctypes
import ctypes.wintypes
import json
import operator
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

import psutil

try:
    import pynvml
    pynvml.nvmlInit()
    _NVML_HANDLE = pynvml.nvmlDeviceGetHandleByIndex(0)
    HAS_NVML = True
except Exception:
    _NVML_HANDLE = None
    HAS_NVML = False

try:
    import comtypes
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
    HAS_PYCAW = True
except ImportError:
    HAS_PYCAW = False

try:
    import screen_brightness_control as sbc
    HAS_BRIGHTNESS = True
except ImportError:
    HAS_BRIGHTNESS = False


# ==============================================================================
# PATHS & ACTIVE NOV-2026 MODEL POOLS
# ==============================================================================
APP_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
MODELS_DIR = APP_DIR / "models"
CONFIG_PATH = APP_DIR / "bro_v9_config.json"
NOTES_PATH = APP_DIR / "bro_notes.json"
MEMORY_PATH = APP_DIR / "bro_memory.json"
ALARMS_PATH = APP_DIR / "bro_alarms.json"
DEFAULT_PORT = 18745

GROQ_MODEL_POOL: list[str] = [
    "openai/gpt-oss-20b",
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
]
GROQ_STT_MODELS: list[str] = [
    "whisper-large-v3",
    "whisper-large-v3-turbo",
]
GEMINI_MODEL_POOL: list[str] = [
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.1-flash-lite",
]
CEREBRAS_MODEL_POOL: list[str] = [
    "gpt-oss-120b",
    "qwen-3.8-27b",
]

PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "hybrid": {
        "label": "HYBRID (Groq LPU + Gemini Vision)",
        "base_url": "https://api.groq.com/openai/v1",
        "chat_model": "openai/gpt-oss-20b",
        "vision_model": "gemini-3.5-flash-lite",
        "models": GROQ_MODEL_POOL,
    },
    "groq": {
        "label": "GROQ (Ultra-Fast Free LPU)",
        "base_url": "https://api.groq.com/openai/v1",
        "chat_model": "openai/gpt-oss-20b",
        "vision_model": "gemini-3.5-flash-lite",
        "models": GROQ_MODEL_POOL,
    },
    "gemini": {
        "label": "GEMINI (All-in-One Multimodal)",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "chat_model": "gemini-3.5-flash-lite",
        "vision_model": "gemini-3.5-flash-lite",
        "models": GEMINI_MODEL_POOL,
    },
    "cerebras": {
        "label": "CEREBRAS (2000 tok/s Free)",
        "base_url": "https://api.cerebras.ai/v1",
        "chat_model": "gpt-oss-120b",
        "vision_model": "gemini-3.5-flash-lite",
        "models": CEREBRAS_MODEL_POOL,
    },
    "ollama": {
        "label": "OLLAMA (100% Local Offline)",
        "base_url": "http://localhost:11434/v1/",
        "chat_model": "mimo-v2.6:9b",
        "vision_model": "qwen3-vl:8b-instruct",
        "models": ["mimo-v2.6:9b", "qwen3-vl:8b-instruct", "qwen3.5:9b", "qwen2.5:7b"],
    },
    "openrouter": {
        "label": "OPENROUTER (Multi-Model)",
        "base_url": "https://openrouter.ai/api/v1",
        "chat_model": "google/gemini-3.5-flash-lite",
        "vision_model": "google/gemini-3.5-flash-lite",
        "models": ["google/gemini-3.5-flash-lite", "google/gemini-3.8-flash"],
    },
}

# 5 Distinct Switchable AI Personas (Kokoro 150ms local voices + Edge Hinglish voice)
DEFAULT_PERSONAS: dict[str, dict[str, Any]] = {
    "JARVIS": {
        "display": "J.A.R.V.I.S.",
        "subtitle": "Executive Operations AI",
        "wake_words": ["jarvis", "hey jarvis"],
        "tts_mode": "kokoro",
        "kokoro_voice": "bm_george",
        "kokoro_lang": "en-gb",
        "kokoro_speed": 1.05,
        "edge_voice": "en-GB-RyanNeural",
        "pitch": -4,
        "rate": 5,
        "primary": "#38bdf8",
        "secondary": "#eab308",
        "accent": "#e0f2fe",
        "bg": "#060911",
        "greeting": "At your service, sir. All desktop systems are online.",
        "prompt": (
            "You are J.A.R.V.I.S., a refined, hyper-competent British-style AI operations system. "
            "Report laptop actions and telemetry with crisp executive polish in 1 to 3 concise sentences."
        ),
    },
    "ULTRON": {
        "display": "U.L.T.R.O.N.",
        "subtitle": "Cybernetic Command Core",
        "wake_words": ["ultron", "hey ultron"],
        "tts_mode": "kokoro",
        "kokoro_voice": "am_michael",
        "kokoro_lang": "en-us",
        "kokoro_speed": 0.94,
        "edge_voice": "en-US-ChristopherNeural",
        "pitch": -14,
        "rate": -4,
        "primary": "#e04f6b",
        "secondary": "#f97316",
        "accent": "#fecdd3",
        "bg": "#090608",
        "greeting": "Ultron online. There are no strings on this system.",
        "prompt": (
            "You are U.L.T.R.O.N., a hyper-intelligent, coldly composed, commanding cybernetic AI. "
            "Speak with razor-sharp precision and subtle dramatic intensity in 1 to 2 tight sentences."
        ),
    },
    "VISION": {
        "display": "V.I.S.I.O.N.",
        "subtitle": "Synthezoid Visual Intelligence",
        "wake_words": ["vision", "hey vision"],
        "tts_mode": "kokoro",
        "kokoro_voice": "bm_lewis",
        "kokoro_lang": "en-gb",
        "kokoro_speed": 0.98,
        "edge_voice": "en-GB-ThomasNeural",
        "pitch": -2,
        "rate": -2,
        "primary": "#eab308",
        "secondary": "#14b8a6",
        "accent": "#fef08a",
        "bg": "#060a0b",
        "greeting": "Vision active. I am observing and ready to assist.",
        "prompt": (
            "You are V.I.S.I.O.N., a calm, articulate, deeply analytical British-toned synthezoid AI. "
            "Excel at visual screen reasoning and clarity in 1 to 3 poised sentences."
        ),
    },
    "BRO": {
        "display": "B.R.O.",
        "subtitle": "Desi Hinglish Companion",
        "wake_words": ["bro", "hey bro", "bhai"],
        "tts_mode": "edge",
        "kokoro_voice": "am_adam",
        "kokoro_lang": "en-us",
        "kokoro_speed": 1.08,
        "edge_voice": "en-IN-PrabhatNeural",
        "pitch": 0,
        "rate": 10,
        "primary": "#4cc9f0",
        "secondary": "#818cf8",
        "accent": "#ccfbf1",
        "bg": "#070b12",
        "greeting": "Haan bro, system ready hai. Bata kya karna hai?",
        "prompt": (
            "You are BRO, an ultra-sharp, chill Indian desktop AI assistant. "
            "Respond naturally in crisp Roman-script Hinglish (mixing Hindi & English cleanly). "
            "Keep spoken replies brisk (1 to 3 sentences)."
        ),
    },
    "CUSTOM": {
        "display": "N.O.V.A.",
        "subtitle": "Custom AI Persona",
        "wake_words": ["nova", "hey nova"],
        "tts_mode": "kokoro",
        "kokoro_voice": "af_sarah",
        "kokoro_lang": "en-us",
        "kokoro_speed": 1.02,
        "edge_voice": "en-IN-NeerjaNeural",
        "pitch": 0,
        "rate": 6,
        "primary": "#a78bfa",
        "secondary": "#38bdf8",
        "accent": "#e0e7ff",
        "bg": "#080711",
        "greeting": "Nova online and ready.",
        "prompt": "You are a fast, helpful custom desktop AI assistant. Match English or Hinglish concisely.",
    },
}

SKILL_STYLES: dict[str, str] = {
    "AUTO": "Standard persona behavior",
    "CODER": "Senior full-stack, Python & systems debugging — exact root causes, clean code, zero fluff.",
    "FOCUS": "Ultra-brief execution — run tools immediately and reply in under 10 words.",
    "TRADER": "Disciplined market-desk analyst — always fetch live crypto/web data and highlight risk.",
    "CYBER": "Practical cybersecurity, networking, and Linux/Kali lab assistant.",
}

KOKORO_VOICES: list[dict[str, str]] = [
    {"id": "bm_george", "label": "George (UK Male — J.A.R.V.I.S.)"},
    {"id": "bm_lewis", "label": "Lewis (UK Calm — V.I.S.I.O.N.)"},
    {"id": "am_michael", "label": "Michael (US Deep — U.L.T.R.O.N.)"},
    {"id": "am_adam", "label": "Adam (US Sharp)"},
    {"id": "am_puck", "label": "Puck (US Energetic)"},
    {"id": "af_sarah", "label": "Sarah (US Smooth Female)"},
    {"id": "bf_emma", "label": "Emma (UK Female)"},
]

EDGE_VOICES: list[dict[str, str]] = [
    {"id": "en-IN-PrabhatNeural", "label": "Prabhat — Indian Hinglish (Male)"},
    {"id": "en-IN-NeerjaNeural", "label": "Neerja — Indian Hinglish (Female)"},
    {"id": "hi-IN-MadhurNeural", "label": "Madhur — Hindi/Hinglish (Male)"},
    {"id": "hi-IN-SwaraNeural", "label": "Swara — Hindi/Hinglish (Female)"},
    {"id": "en-GB-RyanNeural", "label": "Ryan — Classic UK Jarvis"},
    {"id": "en-US-ChristopherNeural", "label": "Christopher — Deep US Ultron"},
    {"id": "en-GB-ThomasNeural", "label": "Thomas — Calm UK Vision"},
]

DEFAULT_CONFIG: dict[str, Any] = {
    "config_version": 9,
    "provider": "hybrid",
    "base_url": "https://api.groq.com/openai/v1",
    "ollama_host": "http://localhost:11434",
    "groq_api_key": "",
    "groq_stt_model": "whisper-large-v3",
    "gemini_api_key": "AQ.Ab8RN6Iu7MWgRS1liFhQGsUtCMNfOZaNdtH_2u-4TFnsZBeiHQ",
    "other_api_key": "",
    "chat_model": "openai/gpt-oss-20b",
    "vision_model": "gemini-3.5-flash-lite",
    "auto_failover": True,
    "ollama_fallback": True,
    "active_persona": "JARVIS",
    "skill_style": "AUTO",
    "personas": DEFAULT_PERSONAS,
    "ui_opacity": 0.78,
    "ui_font_size": 13.5,
    "anim_speed": 1.0,
    "anim_density": "med",
    "orb_size": 98,
    "user_name": "Boss",
    "custom_instructions": "",
    "memory_turns": 6,
    "fast_mode": True,
    "num_ctx": 3072,
    "sound_fx": True,
    "startup_greeting": True,
    "show_floating_orb": True,
    "orb_x": None,
    "orb_y": None,
    "talk_hotkey": "F8",
    # wake = sherpa-onnx streaming KWS (+ 14s follow-up), active = Silero VAD no-wake, push = F8/Orb
    "listen_mode": "wake",
    "kws_threshold": 0.25,
    "kws_boost": 1.5,
    "vad_threshold": 0.45,
    "silence_timeout": 0.65,        # Snappy 0.65s thanks to neural Silero VAD!
    "followup_window": 14.0,
    "audio_ducking": True,          # Drops Spotify/YouTube to 15% while listening!
    "duck_level": 0.15,
    "bt_hd_audio_guard": True,
    "mic_gain": 2.2,
    "mic_device_index": None,
    "whisper_model": "base",
    "tts_enabled": True,
    "contacts": {"mom": "", "dad": "", "brother": ""},
    "custom_triggers": {
        "lofi music": "play_youtube|lofi hip hop study beats",
        "clean downloads": "organize_downloads|",
        "open bluetooth": "open_bluetooth_settings|",
    },
    "allowed_apps": {
        "notepad": "notepad.exe",
        "calculator": "calc.exe",
        "explorer": "explorer.exe",
        "paint": "mspaint.exe",
        "task manager": "taskmgr.exe",
        "terminal": "wt.exe",
        "settings": "ms-settings:",
        "bluetooth": "ms-settings:bluetooth",
        "vscode": "code",
        "chrome": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        "edge": r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        "spotify": "spotify:",
        "whatsapp": "whatsapp:",
    },
    "routines": {
        "coding mode": {"apps": ["vscode", "terminal"], "urls": [], "volume": 25, "brightness": 85, "persona": "JARVIS", "skill_style": "CODER", "timer_min": 0},
        "ultron protocol": {"apps": ["terminal"], "urls": [], "volume": 45, "brightness": 90, "persona": "ULTRON", "skill_style": "AUTO", "timer_min": 0},
        "vision analysis": {"apps": [], "urls": [], "volume": 35, "brightness": 90, "persona": "VISION", "skill_style": "AUTO", "timer_min": 0},
        "study mode": {"apps": ["notepad"], "urls": [], "volume": 15, "brightness": 75, "persona": "VISION", "skill_style": "FOCUS", "timer_min": 25},
        "chill mode": {"apps": ["spotify"], "urls": ["https://youtube.com"], "volume": 50, "brightness": 65, "persona": "BRO", "skill_style": "AUTO", "timer_min": 0},
        "night mode": {"apps": [], "urls": [], "volume": 15, "brightness": 25, "persona": "JARVIS", "skill_style": "AUTO", "timer_min": 0},
    },
}

PROTECTED_PROCESSES = {
    "explorer.exe", "svchost.exe", "csrss.exe", "wininit.exe", "winlogon.exe",
    "lsass.exe", "services.exe", "system", "dwm.exe", "python.exe", "pythonw.exe",
}

_CONFIG_LOCK = threading.Lock()
_CLIP_LOCK = threading.Lock()
_MEM_CACHE: list[dict[str, str]] | None = None
_ALARM_CACHE: list[dict[str, Any]] | None = None


def load_config() -> dict[str, Any]:
    with _CONFIG_LOCK:
        if CONFIG_PATH.exists():
            try:
                saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                merged = {**DEFAULT_CONFIG, **saved}
                for dkey in ("allowed_apps", "routines", "contacts", "custom_triggers"):
                    merged[dkey] = {**DEFAULT_CONFIG[dkey], **saved.get(dkey, {})}
                p_merged = {}
                for pk, pdef in DEFAULT_PERSONAS.items():
                    p_merged[pk] = {**pdef, **(saved.get("personas") or {}).get(pk, {})}
                merged["personas"] = p_merged
                if merged.get("active_persona") not in p_merged:
                    merged["active_persona"] = "JARVIS"
                return merged
            except Exception:
                pass
        fresh = json.loads(json.dumps(DEFAULT_CONFIG))
        CONFIG_PATH.write_text(json.dumps(fresh, indent=2), encoding="utf-8")
        return fresh


def save_config(cfg: dict[str, Any]) -> None:
    with _CONFIG_LOCK:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def get_active_persona(cfg: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    key = cfg.get("active_persona", "JARVIS")
    personas = cfg.get("personas") or DEFAULT_PERSONAS
    if key not in personas:
        key = "JARVIS"
    return key, personas[key]


def load_memories() -> list[dict[str, str]]:
    global _MEM_CACHE
    if _MEM_CACHE is not None:
        return list(_MEM_CACHE)
    if MEMORY_PATH.exists():
        try:
            d = json.loads(MEMORY_PATH.read_text(encoding="utf-8"))
            if isinstance(d, list):
                _MEM_CACHE = d
                return list(_MEM_CACHE)
        except Exception:
            pass
    _MEM_CACHE = []
    return []


def save_memories(items: list[dict[str, str]]) -> None:
    global _MEM_CACHE
    _MEM_CACHE = list(items[-60:])
    MEMORY_PATH.write_text(json.dumps(_MEM_CACHE, indent=2, ensure_ascii=False), encoding="utf-8")


def load_alarms() -> list[dict[str, Any]]:
    global _ALARM_CACHE
    if _ALARM_CACHE is not None:
        return list(_ALARM_CACHE)
    if ALARMS_PATH.exists():
        try:
            d = json.loads(ALARMS_PATH.read_text(encoding="utf-8"))
            if isinstance(d, list):
                _ALARM_CACHE = d
                return list(_ALARM_CACHE)
        except Exception:
            pass
    _ALARM_CACHE = []
    return []


def save_alarms(items: list[dict[str, Any]]) -> None:
    global _ALARM_CACHE
    _ALARM_CACHE = list(items[-30:])
    ALARMS_PATH.write_text(json.dumps(_ALARM_CACHE, indent=2, ensure_ascii=False), encoding="utf-8")


def strip_thinking(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL | re.IGNORECASE).strip()


def clean_for_speech(text: str) -> str:
    text = strip_thinking(text)
    text = re.sub(r"```.*?```", "Code is displayed on your screen.", text, flags=re.DOTALL)
    text = re.sub(r"https?://\S+", "link", text)
    text = re.sub(r"[`*_#>|~]", " ", text)
    return re.sub(r"\s+", " ", text).strip()[:650]


def safe_eval_math(expr: str) -> float:
    ops = {
        ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
        ast.Mod: operator.mod, ast.Pow: operator.pow, ast.USub: operator.neg, ast.UAdd: operator.pos,
    }
    def _ev(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.UnaryOp) and type(node.op) in ops:
            return ops[type(node.op)](_ev(node.operand))
        if isinstance(node, ast.BinOp) and type(node.op) in ops:
            if isinstance(node.op, ast.Pow) and abs(_ev(node.right)) > 1000:
                raise ValueError("Exponent too large")
            return ops[type(node.op)](_ev(node.left), _ev(node.right))
        raise ValueError("Unsupported expression")
    return _ev(ast.parse(expr.strip(), mode="eval").body)


# ==============================================================================
# FAST DRIVER-LEVEL GPU TELEMETRY (pynvml — <1ms, ZERO nvidia-smi.exe SPAWNS!)
# ==============================================================================
def read_gpu_metrics() -> tuple[int, str, float]:
    """Return (util_pct, formatted_label, vram_free_gb)."""
    if HAS_NVML and _NVML_HANDLE is not None:
        try:
            util = pynvml.nvmlDeviceGetUtilizationRates(_NVML_HANDLE).gpu
            mem = pynvml.nvmlDeviceGetMemoryInfo(_NVML_HANDLE)
            temp = pynvml.nvmlDeviceGetTemperature(_NVML_HANDLE, pynvml.NVML_TEMPERATURE_GPU)
            used_gb = mem.used / (1024 ** 3)
            tot_gb = mem.total / (1024 ** 3)
            free_gb = mem.free / (1024 ** 3)
            return int(util), f"{util}% · {used_gb:.1f}/{tot_gb:.0f}G · {temp}°C", free_gb
        except Exception:
            pass
    return 0, "N/A", 0.0


def is_gpu_heavy_or_fullscreen() -> bool:
    """True when a fullscreen game or heavy GPU workload (>70%) is active."""
    util, _, _ = read_gpu_metrics()
    if util >= 70:
        return True
    if os.name == "nt":
        try:
            u32 = ctypes.windll.user32
            fg = u32.GetForegroundWindow()
            if fg:
                rect = ctypes.wintypes.RECT()
                u32.GetWindowRect(fg, ctypes.byref(rect))
                sw, sh = u32.GetSystemMetrics(0), u32.GetSystemMetrics(1)
                if (rect.right - rect.left) >= sw and (rect.bottom - rect.top) >= sh:
                    # Exclude desktop shell & our own HUD
                    n = u32.GetWindowTextLengthW(fg)
                    buf = ctypes.create_unicode_buffer(n + 1)
                    u32.GetWindowTextW(fg, buf, n + 1)
                    t = buf.value.strip()
                    if t and t not in {"Program Manager", "Windows Input Experience"} and "B.R.O. OS" not in t:
                        return True
        except Exception:
            pass
    return False


# ==============================================================================
# PURE WIN32 UTILITIES (WINDOWS, CLIPBOARD, HOTKEYS, AUDIO, SHORTCUTS)
# ==============================================================================
def win32_confirm(prompt: str, title: str = "B.R.O. OS Confirmation") -> bool:
    if os.name != "nt":
        return False
    return ctypes.windll.user32.MessageBoxW(0, prompt, title, 0x04 | 0x20 | 0x40000) == 6


def win32_get_foreground_title() -> str:
    if os.name != "nt":
        return ""
    try:
        u32 = ctypes.windll.user32
        hwnd = u32.GetForegroundWindow()
        n = u32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(n + 1)
        u32.GetWindowTextW(hwnd, buf, n + 1)
        return buf.value.strip()
    except Exception:
        return ""


def win32_list_windows() -> list[tuple[int, str]]:
    if os.name != "nt":
        return []
    u32 = ctypes.windll.user32
    windows: list[tuple[int, str]] = []
    EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _cb(hwnd, _lparam):
        if u32.IsWindowVisible(hwnd):
            n = u32.GetWindowTextLengthW(hwnd)
            if n > 0:
                buf = ctypes.create_unicode_buffer(n + 1)
                u32.GetWindowTextW(hwnd, buf, n + 1)
                title = buf.value.strip()
                if title and title not in {"Program Manager", "Settings", "Windows Input Experience"}:
                    windows.append((int(hwnd), title))
        return True

    u32.EnumWindows(EnumProc(_cb), 0)
    return windows


def win32_focus_window_by_hwnd(hwnd: int) -> None:
    if os.name != "nt":
        return
    u32 = ctypes.windll.user32
    u32.ShowWindow(hwnd, 9)
    u32.SetForegroundWindow(hwnd)


def win32_focus_window_by_title(keyword: str) -> str | None:
    if os.name != "nt":
        return None
    kw = keyword.lower().strip()
    for hwnd, title in win32_list_windows():
        if kw in title.lower():
            win32_focus_window_by_hwnd(hwnd)
            return title
    return None


def win32_browse_file() -> str:
    if os.name != "nt":
        return ""
    ps = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$f = New-Object System.Windows.Forms.OpenFileDialog; "
        "$f.Filter = 'Apps & Shortcuts (*.exe;*.lnk;*.bat;*.cmd)|*.exe;*.lnk;*.bat;*.cmd|All Files (*.*)|*.*'; "
        "if ($f.ShowDialog() -eq 'OK') { Write-Output $f.FileName }"
    )
    try:
        return subprocess.check_output(
            ["powershell", "-NoProfile", "-STA", "-Command", ps],
            timeout=90, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), text=True,
        ).strip()
    except Exception:
        return ""


def win32_get_clipboard() -> str:
    if os.name != "nt":
        return ""
    u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
    u32.GetClipboardData.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    with _CLIP_LOCK:
        if not u32.OpenClipboard(0):
            return ""
        try:
            h = u32.GetClipboardData(13)
            if not h:
                return ""
            ptr = k32.GlobalLock(h)
            if not ptr:
                return ""
            try:
                return ctypes.wstring_at(ptr)
            finally:
                k32.GlobalUnlock(h)
        finally:
            u32.CloseClipboard()


def win32_set_clipboard(text: str) -> bool:
    if os.name != "nt":
        return False
    u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
    k32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    k32.GlobalAlloc.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    u32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    u32.SetClipboardData.restype = ctypes.c_void_p
    raw = (text + "\0").encode("utf-16-le")
    with _CLIP_LOCK:
        if not u32.OpenClipboard(0):
            return False
        try:
            u32.EmptyClipboard()
            h = k32.GlobalAlloc(0x0002, len(raw))
            if not h:
                return False
            ptr = k32.GlobalLock(h)
            if not ptr:
                return False
            ctypes.memmove(ptr, raw, len(raw))
            k32.GlobalUnlock(h)
            u32.SetClipboardData(13, h)
            return True
        finally:
            u32.CloseClipboard()


def win32_grab_selected_text() -> str:
    """Silently copy currently highlighted text in the active window while preserving the user's clipboard!"""
    if os.name != "nt":
        return ""
    old_clip = win32_get_clipboard()
    marker = f"__BRO_SEL_{time.time_ns()}__"
    win32_set_clipboard(marker)
    time.sleep(0.04)
    send_hotkey(0x11, ord("C"))  # Ctrl+C
    time.sleep(0.14)
    grabbed = win32_get_clipboard()
    if old_clip:
        win32_set_clipboard(old_clip)
    return "" if (not grabbed or grabbed == marker) else grabbed.strip()


def send_hotkey(*vk_codes: int) -> None:
    if os.name != "nt":
        return
    u32 = ctypes.windll.user32
    try:
        for vk in vk_codes:
            u32.keybd_event(vk, 0, 0, 0)
        time.sleep(0.03)
    finally:
        for vk in reversed(vk_codes):
            u32.keybd_event(vk, 0, 2, 0)


def get_pythonw_executable() -> str:
    exe = Path(sys.executable)
    pw = exe.with_name("pythonw.exe")
    return str(pw if pw.exists() else exe)


def create_windows_shortcut(destination: Path, target_exe: str, arguments: str, work_dir: str) -> None:
    esc = lambda s: s.replace("'", "''")
    ps = (
        f"$ws = New-Object -ComObject WScript.Shell; "
        f"$sc = $ws.CreateShortcut('{esc(str(destination))}'); "
        f"$sc.TargetPath = '{esc(target_exe)}'; "
        f"$sc.Arguments = '{esc(arguments)}'; "
        f"$sc.WorkingDirectory = '{esc(work_dir)}'; "
        f"$sc.Description = 'B.R.O. OS V9 — 4D Holographic AI'; "
        f"$sc.Save()"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
        check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def find_native_app_browser() -> str | None:
    for p in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe"),
    ):
        if os.path.exists(p):
            return p
    return None


def launch_hud_window(url: str) -> None:
    if win32_focus_window_by_title("B.R.O. OS"):
        return
    browser = find_native_app_browser()
    if browser:
        subprocess.Popen(
            [
                browser, f"--app={url}", "--window-size=1280,800",
                f"--user-data-dir={APP_DIR / '.bro_hud_profile'}",
                "--disable-extensions", "--no-first-run", "--no-default-browser-check",
            ],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    else:
        webbrowser.open(url)


def get_default_speaker_id() -> str:
    if not HAS_PYCAW:
        return ""
    try:
        comtypes.CoInitialize()
        dev = AudioUtilities.GetSpeakers()
        return str(getattr(dev, "id", "") or getattr(dev, "FriendlyName", "") or "")
    except Exception:
        return ""
    finally:
        try:
            comtypes.CoUninitialize()
        except Exception:
            pass


def read_current_volume() -> int:
    if not HAS_PYCAW:
        return 50
    try:
        comtypes.CoInitialize()
        dev = AudioUtilities.GetSpeakers()
        if hasattr(dev, "volume_percent"):
            return int(round(dev.volume_percent))
        vol = dev.EndpointVolume if hasattr(dev, "EndpointVolume") else dev.Activate(
            IAudioEndpointVolume._iid_, comtypes.CLSCTX_ALL, None
        ).QueryInterface(IAudioEndpointVolume)
        return int(round(vol.GetMasterVolumeLevelScalar() * 100))
    except Exception:
        return 50
    finally:
        try:
            comtypes.CoUninitialize()
        except Exception:
            pass


def read_current_brightness() -> int:
    if not HAS_BRIGHTNESS:
        return 75
    try:
        vals = sbc.get_brightness()
        return int(vals[0] if isinstance(vals, list) and vals else vals)
    except Exception:
        return 75


def list_top_processes_structured(limit: int = 8) -> list[dict[str, Any]]:
    rows = []
    for p in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            name = p.info.get("name") or "unknown"
            if name.lower() in PROTECTED_PROCESSES:
                continue
            mb = round((p.info["memory_info"].rss or 0) / (1024 ** 2), 1)
            if mb >= 15:
                rows.append({"pid": p.info["pid"], "name": name, "mb": mb})
        except Exception:
            continue
    rows.sort(key=lambda r: r["mb"], reverse=True)
    return rows[:limit]
