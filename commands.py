"""
BRO_V9 / commands.py
Tier 1 (<20ms) Deterministic + Fuzzy Python Command Engine:
- Auto App Discovery (Start Menu + Desktop + Microsoft Store UWP via Get-StartApps)
- RapidFuzz fuzzy app & open-window matching (tolerates speech-to-text typos!)
- Compound Command Splitter ("open chrome aur volume 35 kar do" -> executes both in <20ms)
- Highlight-to-Ask Interceptor ("explain this", "fix this", "define this" -> grabs selected text)
- 45 Safe Real Windows OS Actions
"""

from __future__ import annotations

import ctypes
import datetime
import difflib
import html
import inspect
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
from pathlib import Path
from typing import Any, Callable

import psutil

from config import (
    APP_DIR,
    DEFAULT_PERSONAS,
    HAS_BRIGHTNESS,
    HAS_PYCAW,
    NOTES_PATH,
    PROTECTED_PROCESSES,
    SKILL_STYLES,
    list_top_processes_structured,
    load_alarms,
    load_memories,
    read_current_brightness,
    read_current_volume,
    read_gpu_metrics,
    safe_eval_math,
    save_alarms,
    save_memories,
    send_hotkey,
    win32_confirm,
    win32_focus_window_by_hwnd,
    win32_focus_window_by_title,
    win32_get_clipboard,
    win32_get_foreground_title,
    win32_grab_selected_text,
    win32_list_windows,
    win32_set_clipboard,
)

try:
    from rapidfuzz import fuzz, process as rf_process
    HAS_RAPIDFUZZ = True
except ImportError:
    HAS_RAPIDFUZZ = False

try:
    import comtypes
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
except ImportError:
    pass

try:
    import screen_brightness_control as sbc
except ImportError:
    pass

try:
    import mss
    from PIL import Image
    HAS_VISION = True
except ImportError:
    HAS_VISION = False


def fuzzy_best_match(query: str, choices: list[str], cutoff: int = 76) -> str | None:
    """Match noisy voice text against app names or open window titles."""
    q = query.strip().lower()
    if not q or not choices:
        return None
    # 1. Exact or substring match first (fastest & highest confidence)
    for c in choices:
        cl = c.lower()
        if q == cl or q == cl.replace(" ", ""):
            return c
    for c in choices:
        if len(q) >= 3 and q in c.lower():
            return c
    # 2. RapidFuzz (WRatio handles partial/typo matches cleanly)
    if HAS_RAPIDFUZZ:
        hit = rf_process.extractOne(q, choices, scorer=fuzz.WRatio, score_cutoff=cutoff)
        if hit:
            return hit[0]
        return None
    # 3. Stdlib difflib fallback
    matches = difflib.get_close_matches(q, [c.lower() for c in choices], n=1, cutoff=cutoff / 100.0)
    if matches:
        for c in choices:
            if c.lower() == matches[0]:
                return c
    return None


def coerce_tool_args(fn: Callable[..., Any], raw_args: dict[str, Any]) -> dict[str, Any]:
    sig = inspect.signature(fn)
    cleaned: dict[str, Any] = {}
    for k, v in (raw_args or {}).items():
        if k not in sig.parameters or v is None:
            continue
        ann = str(sig.parameters[k].annotation).lower()
        try:
            if "bool" in ann and isinstance(v, str):
                cleaned[k] = v.strip().lower() in {"true", "1", "yes", "on"}
            elif "int" in ann and not isinstance(v, bool):
                cleaned[k] = int(float(str(v).replace("%", "").strip()))
            elif "float" in ann and not isinstance(v, bool):
                cleaned[k] = float(str(v).replace(",", "").strip())
            else:
                cleaned[k] = v
        except Exception:
            cleaned[k] = v
    return cleaned


class CommandEngine:
    """
    Zero-latency local OS command engine.
    Returns (handled: bool, response_or_augmented_prompt: str, is_highlight_prompt: bool)
    """

    def __init__(
        self,
        get_config: Callable[[], dict[str, Any]],
        start_timer_cb: Callable[[int, str], None],
        switch_persona_cb: Callable[[str], None],
        switch_skill_cb: Callable[[str], None],
        vision_analyze_cb: Callable[[str], str],
    ):
        self.get_config = get_config
        self.start_timer_cb = start_timer_cb
        self.switch_persona_cb = switch_persona_cb
        self.switch_skill_cb = switch_skill_cb
        self.vision_analyze_cb = vision_analyze_cb

        # Auto-discovered Windows apps (Start Menu + Desktop + Microsoft Store UWP)
        self.discovered_apps: dict[str, str] = {}
        self._index_lock = threading.Lock()

        self.tool_map: dict[str, Callable[..., str]] = {
            "get_system_stats": self.tool_get_system_stats,
            "get_top_processes": self.tool_get_top_processes,
            "kill_process_by_pid": self.tool_kill_process_by_pid,
            "network_info": self.tool_network_info,
            "get_datetime": self.tool_get_datetime,
            "get_weather": self.tool_get_weather,
            "crypto_price": self.tool_crypto_price,
            "calculate": self.tool_calculate,
            "convert_currency": self.tool_convert_currency,
            "open_app": self.tool_open_app,
            "close_app": self.tool_close_app,
            "list_open_windows": self.tool_list_open_windows,
            "focus_window": self.tool_focus_window,
            "run_routine": self.tool_run_routine,
            "switch_persona": self.tool_switch_persona,
            "set_skill_style": self.tool_set_skill_style,
            "open_folder": self.tool_open_folder,
            "open_url": self.tool_open_url,
            "search_web": self.tool_search_web,
            "play_youtube": self.tool_play_youtube,
            "web_lookup": self.tool_web_lookup,
            "set_volume": self.tool_set_volume,
            "set_brightness": self.tool_set_brightness,
            "media_control": self.tool_media_control,
            "window_control": self.tool_window_control,
            "type_text": self.tool_type_text,
            "send_whatsapp": self.tool_send_whatsapp,
            "take_screenshot": self.tool_take_screenshot,
            "analyze_screen": self.tool_analyze_screen,
            "set_timer": self.tool_set_timer,
            "set_alarm": self.tool_set_alarm,
            "list_alarms": self.tool_list_alarms,
            "clipboard_tool": self.tool_clipboard,
            "manage_notes": self.tool_manage_notes,
            "remember_fact": self.tool_remember_fact,
            "recall_memory": self.tool_recall_memory,
            "forget_fact": self.tool_forget_fact,
            "find_files": self.tool_find_files,
            "read_file_preview": self.tool_read_file_preview,
            "create_desktop_file": self.tool_create_desktop_file,
            "organize_downloads": self.tool_organize_downloads,
            "empty_recycle_bin": self.tool_empty_recycle_bin,
            "open_bluetooth_settings": self.tool_open_bluetooth_settings,
            "run_safe_command": self.tool_run_safe_command,
            "power_action": self.tool_power_action,
        }

    # --- Background Zero-Setup Windows App Indexer ---
    def index_installed_apps_async(self) -> None:
        threading.Thread(target=self.index_installed_apps, daemon=True).start()

    def index_installed_apps(self) -> int:
        found: dict[str, str] = {}
        skip = ("uninstall", "help", "readme", "manual", "website", "documentation", "license", "release notes")

        # 1. Start Menu & Desktop .lnk shortcuts
        roots = [
            Path(os.environ.get("ProgramData", r"C:\ProgramData")) / r"Microsoft\Windows\Start Menu\Programs",
            Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs",
            Path.home() / "Desktop",
        ]
        for rd in roots:
            if not rd.exists():
                continue
            try:
                for p in rd.rglob("*.lnk"):
                    stem = p.stem.lower().strip()
                    if stem and not any(s in stem for s in skip):
                        found.setdefault(stem, str(p))
            except Exception:
                pass

        # 2. Microsoft Store / UWP apps via Get-StartApps (catches WhatsApp, Spotify, Calculator, Terminal, etc.)
        if os.name == "nt":
            try:
                out = subprocess.check_output(
                    ["powershell", "-NoProfile", "-Command", "Get-StartApps | ConvertTo-Json -Compress"],
                    timeout=6,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    text=True,
                    errors="ignore",
                ).strip()
                if out:
                    items = json.loads(out)
                    if isinstance(items, dict):
                        items = [items]
                    for it in items:
                        name = str(it.get("Name") or "").lower().strip()
                        appid = str(it.get("AppID") or "").strip()
                        if name and appid and not any(s in name for s in skip):
                            found.setdefault(name, f"shell:AppsFolder\\{appid}")
            except Exception:
                pass

        with self._index_lock:
            self.discovered_apps = found
        return len(found)

    def get_all_apps_map(self) -> dict[str, str]:
        with self._index_lock:
            merged = dict(self.discovered_apps)
        # User-configured apps always override auto-discovered paths
        merged.update({k.lower(): v for k, v in (self.get_config().get("allowed_apps") or {}).items()})
        return merged

    def exec_tool(self, fn_name: str, raw_args: Any) -> str:
        fn = self.tool_map.get(fn_name)
        if not fn:
            return f"Unknown tool: {fn_name}"
        try:
            if isinstance(raw_args, str):
                parsed = json.loads(raw_args) if raw_args.strip() else {}
            elif isinstance(raw_args, dict):
                parsed = raw_args
            else:
                parsed = {}
            return str(fn(**coerce_tool_args(fn, parsed)))
        except Exception as err:
            return f"Tool error ({fn_name}): {err}"

    # --- Highlight-to-Ask Detector ("explain this", "fix this", "define this") ---
    def check_highlight_to_ask(self, user_text: str) -> str | None:
        low = re.sub(r"[?!।.]+$", "", user_text.strip().lower()).strip()
        patterns = (
            r"^(?:explain|fix|debug|summarize|translate|define|rewrite|improve|simplify)\s+(?:this|that|it|selected(?:\s+text)?)$",
            r"^(?:what does this mean|what is this|ye kya hai|ise explain karo|isko fix karo|isko samjhao|iska matlab kya hai)$",
        )
        if not any(re.match(p, low) for p in patterns):
            return None
        selected = win32_grab_selected_text()
        if not selected:
            return None
        win_title = win32_get_foreground_title()
        ctx = f" (from window '{win_title}')" if win_title else ""
        return f"User request: {user_text}\nHighlighted text{ctx}:\n```\n{selected[:2600]}\n```"

    # --- Tier 1 Compound Command Router ("open chrome aur volume 35 kar do") ---
    def try_tier1(self, user_text: str) -> str | None:
        raw = user_text.strip()
        if not raw:
            return None

        # First try full phrase as a single command (important for YouTube/Google queries containing "and"!)
        single = self._try_single_clause(raw)
        if single is not None:
            return single

        # Compound splitting on natural English + Hinglish connectors (only if ALL clauses resolve locally!)
        clauses = [c.strip() for c in re.split(r"\s+(?:and then|and|then|aur|phir|fir)\s+|,\s*", raw, flags=re.IGNORECASE) if c.strip()]
        if 2 <= len(clauses) <= 4:
            # Avoid splitting conversational sentences ("what is X and Y?")
            if any(clauses[0].lower().startswith(q) for q in ("what ", "why ", "how ", "who ", "explain ", "write ", "compare ")):
                return None
            results = []
            for cl in clauses:
                r = self._try_single_clause(cl)
                if r is None:
                    return None  # Let Tier 2 AI handle mixed/complex requests cleanly
                results.append(r)
            return " ".join(results)
        return None

    def _try_single_clause(self, raw: str) -> str | None:
        low = re.sub(r"[?!।.]+$", "", raw.strip().lower()).strip()
        cfg = self.get_config()

        # 0. Custom User 0ms Voice Triggers
        for phrase, action_spec in (cfg.get("custom_triggers") or {}).items():
            pl = phrase.strip().lower()
            if pl and (low == pl or low.startswith(pl + " ")):
                parts = str(action_spec).split("|", 1)
                tname = parts[0].strip()
                targ = parts[1].strip() if len(parts) > 1 else ""
                if tname in self.tool_map:
                    params = list(inspect.signature(self.tool_map[tname]).parameters.keys())
                    return self.exec_tool(tname, {params[0]: targ} if (params and targ) else {})

        # 1. Persona Switch ("switch to ultron", "call vision", "jarvis mode")
        for pk, pspec in (cfg.get("personas") or DEFAULT_PERSONAS).items():
            names = {pk.lower(), re.sub(r"[^a-z0-9]+", "", pspec.get("display", "").lower())}
            names.update(str(w).lower() for w in (pspec.get("wake_words") or []))
            for nm in names:
                if nm and low in {f"{nm} mode", f"switch to {nm}", f"switch to {nm} mode", f"activate {nm}", f"call {nm}"}:
                    return self.tool_switch_persona(pk)

        # 2. Skill Style Switch
        for sk in SKILL_STYLES:
            sl = sk.lower()
            if low in {f"{sl} mode", f"switch to {sl}", f"switch to {sl} mode", f"use {sl} mode"}:
                return self.tool_set_skill_style(sk)

        # 3. Direct Screen Vision
        vision_triggers = (
            "use analyze_screen", "see screen", "look at my screen", "read my screen",
            "what is on my screen", "what's on my screen", "whats on my screen",
            "screen dekho", "screen pe kya hai", "mere screen pe kya hai", "check my screen",
        )
        if any(low.startswith(vt) or vt in low for vt in vision_triggers):
            q = re.sub(r"^use\s+analyze_screen\s+to\s+answer:\s*", "", raw, flags=re.IGNORECASE).strip()
            return self.tool_analyze_screen(q or "Describe what is on my screen concisely and help with anything visible.")

        # 4. System Routines
        for rname in cfg.get("routines", {}):
            rl = rname.lower()
            if low == rl or low in {f"start {rl}", f"run {rl}", f"activate {rl}", f"enable {rl}", f"{rl} chalu karo"}:
                return self.tool_run_routine(rname)

        # 5. Volume & Brightness (English + Hinglish)
        if low in {"mute", "mute audio", "mute volume", "mute sound", "chup", "mute kar", "mute karo", "awaaz band karo"}:
            return self.tool_set_volume(mute=True)
        if low in {"unmute", "unmute audio", "unmute volume", "unmute kar", "unmute karo", "awaaz chalu karo"}:
            return self.tool_set_volume(mute=False)
        if low in {"volume up", "increase volume", "volume badhao", "awaaz badhao", "volume tez karo"}:
            return self.tool_set_volume(level=min(100, read_current_volume() + 15))
        if low in {"volume down", "decrease volume", "volume kam karo", "volume kam kar", "awaaz kam karo"}:
            return self.tool_set_volume(level=max(0, read_current_volume() - 15))
        m = re.search(r"(?:set\s+)?(?:volume|awaaz)(?:\s+to)?\s+(\d{1,3})\s*%?(?:\s+(?:kar|karo|kar do|kar de))?$", low)
        if m and len(low.split()) <= 7:
            return self.tool_set_volume(level=int(m.group(1)))

        if low in {"brightness up", "increase brightness", "brightness badhao", "brightness full", "brightness full karo"}:
            return self.tool_set_brightness(level=100 if "full" in low else min(100, read_current_brightness() + 20))
        if low in {"brightness down", "decrease brightness", "brightness kam karo", "brightness kam kar"}:
            return self.tool_set_brightness(level=max(10, read_current_brightness() - 20))
        m = re.search(r"(?:set\s+)?brightness(?:\s+to)?\s+(\d{1,3})\s*%?(?:\s+(?:kar|karo|kar do|kar de))?$", low)
        if m and len(low.split()) <= 7:
            return self.tool_set_brightness(level=int(m.group(1)))

        # 6. Bluetooth & Switch/Focus Window
        if low in {"bluetooth", "bluetooth settings", "open bluetooth", "bluetooth kholo"}:
            return self.tool_open_bluetooth_settings()
        m = re.match(r"^(?:focus|bring up|switch to|go to)\s+(.+)$", low)
        if m and len(m.group(1).split()) <= 4:
            target_win = m.group(1).strip()
            win_res = self.tool_focus_window(target_win)
            if not win_res.startswith("No open window"):
                return win_res
            # If window isn't open yet, check if it's an installed app and launch it!
            if fuzzy_best_match(target_win, list(self.get_all_apps_map().keys()), cutoff=80):
                return self.tool_open_app(target_win)

        # 7. Open App / Folder / Website (Fuzzy matched!)
        target_open = None
        m = re.match(r"^(?:open|launch|start|run)\s+(.+)$", low)
        if m and len(m.group(1).split()) <= 4:
            target_open = m.group(1).strip()
        else:
            m2 = re.match(r"^(.+?)\s+(?:kholo|khol de|khol do|chalao|chalu karo)$", low)
            if m2 and len(m2.group(1).split()) <= 3:
                target_open = m2.group(1).strip()

        if target_open:
            if target_open in {"desktop", "downloads", "documents", "pictures", "music", "videos"}:
                return self.tool_open_folder(target_open)
            sites = {
                "youtube": "https://youtube.com", "google": "https://google.com", "github": "https://github.com",
                "gmail": "https://mail.google.com", "instagram": "https://instagram.com",
                "bybit": "https://www.bybit.com", "tradingview": "https://www.tradingview.com",
                "tryhackme": "https://tryhackme.com", "chatgpt": "https://chatgpt.com",
            }
            if target_open in sites:
                return self.tool_open_url(sites[target_open])
            if "." in target_open and " " not in target_open:
                return self.tool_open_url(target_open)
            all_apps = self.get_all_apps_map()
            matched_app = fuzzy_best_match(target_open, list(all_apps.keys()), cutoff=78)
            if matched_app:
                return self.tool_open_app(matched_app)

        # 8. Close / Kill App
        target_close = None
        m = re.match(r"^(?:close|kill|quit|exit)\s+(.+)$", low)
        if m and len(m.group(1).split()) <= 3:
            target_close = m.group(1).strip()
        else:
            m2 = re.match(r"^(.+?)\s+(?:band karo|band kar|band kar de)$", low)
            if m2 and len(m2.group(1).split()) <= 3:
                target_close = m2.group(1).strip()
        if target_close:
            if target_close == "tab":
                return self.tool_window_control("close_tab")
            if target_close == "window":
                return self.tool_window_control("close_window")
            return self.tool_close_app(target_close)

        # 9. Media, Windows & Screenshots
        if low in {"pause", "play", "pause music", "play music", "resume", "gaana roko", "gaana chalao"}:
            return self.tool_media_control("play_pause")
        if low in {"next", "next song", "skip", "skip song", "agla gaana"}:
            return self.tool_media_control("next")
        if low in {"previous", "previous song", "last song", "pichla gaana"}:
            return self.tool_media_control("previous")
        if low in {"show desktop", "minimize all", "hide windows", "desktop dikhao"}:
            return self.tool_window_control("show_desktop")
        if low in {"switch window", "alt tab", "next window"}:
            return self.tool_window_control("switch_window")
        if low in {"new tab", "open new tab"}:
            return self.tool_window_control("new_tab")
        if low in {"snap left", "window left"}:
            return self.tool_window_control("snap_left")
        if low in {"snap right", "window right"}:
            return self.tool_window_control("snap_right")
        if low in {"maximize", "maximize window"}:
            return self.tool_window_control("maximize")
        if low in {"minimize", "minimize window"}:
            return self.tool_window_control("minimize")
        if low in {"take screenshot", "screenshot", "save screenshot", "screenshot le", "screenshot lo"}:
            return self.tool_take_screenshot()

        # 10. Timer, Pomodoro & Simple Alarms
        if low in {"pomodoro", "start pomodoro", "focus timer"}:
            return self.tool_set_timer(seconds=1500, label="Pomodoro")
        m = re.match(r"^(?:set\s+(?:a\s+)?)?timer(?:\s+for)?\s+(\d+)\s*(sec|second|seconds|min|minute|minutes|hr|hour|hours)(?:\s+(?:for|to)\s+(.+))?$", low)
        if m:
            qty, unit = int(m.group(1)), m.group(2)
            return self.tool_set_timer(seconds=qty * (3600 if unit.startswith("h") else 60 if unit.startswith("m") else 1), label=(m.group(3) or "Timer").strip())

        # 11. Info, Quick Math, Crypto, YouTube Auto-Play & Lock
        if low in {"time", "what time is it", "whats the time", "what's the time", "date", "kitna baja hai", "time kya hai"}:
            return self.tool_get_datetime()
        if low in {"battery", "stats", "system stats", "pc stats", "gpu", "cpu", "ram", "battery kitni hai"}:
            return self.tool_get_system_stats()
        if low in {"top processes", "whats using ram", "heavy apps", "task list"}:
            return self.tool_get_top_processes()
        if low in {"ip", "my ip", "wifi", "network info", "network stats"}:
            return self.tool_network_info()
        if low in {"open windows", "list windows", "running windows"}:
            return self.tool_list_open_windows()
        if low in {"list alarms", "my alarms", "show alarms"}:
            return self.tool_list_alarms()
        if low in {"weather", "mausam", "weather today"}:
            return self.tool_get_weather()

        m = re.match(r"^(?:calculate|calc|what is)\s+([0-9\s.+\-*/()^%]+)$", low)
        if m:
            expr = m.group(1).replace("^", "**").strip()
            if any(op in expr for op in ("+", "-", "*", "/")):
                return self.tool_calculate(expr)

        m = re.match(r"^(?:play|play\s+on\s+youtube|youtube\s+play)\s+(.+)$", low)
        if m and m.group(1).strip() not in {"music", "video", "pause"}:
            return self.tool_play_youtube(m.group(1).strip())
        m = re.match(r"^(?:youtube|search\s+youtube\s+for)\s+(.+)$", low)
        if m:
            return self.tool_search_web(m.group(1).strip(), engine="youtube")
        m = re.match(r"^(?:google|search\s+google\s+for)\s+(.+)$", low)
        if m:
            return self.tool_search_web(m.group(1).strip(), engine="google")
        m = re.match(r"^(?:btc|bitcoin|eth|ethereum|sol|solana|op|ton|doge|xrp)\s+(?:price|kya hai|kitna hai)$", low)
        if m:
            return self.tool_crypto_price(low.split()[0])
        if low in {"lock", "lock screen", "lock pc", "lock laptop", "screen lock karo"}:
            return self.tool_power_action("lock")

        return None

    # --- 45 Safe Real Windows Tools ---
    def tool_get_system_stats(self) -> str:
        cpu = psutil.cpu_percent(interval=0.12)
        ram = psutil.virtual_memory()
        disk = psutil.disk_usage(os.environ.get("SystemDrive", "C:") + "\\")
        bat = psutil.sensors_battery()
        bat_txt = f"{bat.percent:.0f}% ({'charging' if bat.power_plugged else 'battery'})" if bat else "AC"
        _, gpu_txt, _ = read_gpu_metrics()
        gpu_part = f" | GPU {gpu_txt}" if gpu_txt != "N/A" else ""
        return f"CPU {cpu:.0f}% | RAM {ram.percent:.0f}% ({ram.used / 1024**3:.1f}/{ram.total / 1024**3:.1f} GB) | Disk {disk.free / 1024**3:.0f} GB free | Battery {bat_txt}{gpu_part}."

    def tool_get_top_processes(self) -> str:
        rows = list_top_processes_structured(6)
        return "Top RAM apps: " + ", ".join(f"{r['name']} ({r['mb']:.0f} MB)" for r in rows) + "." if rows else "No heavy apps."

    def tool_kill_process_by_pid(self, pid: int) -> str:
        try:
            p = psutil.Process(int(pid))
            name = p.name()
            if name.lower() in PROTECTED_PROCESSES:
                return f"Protected process: {name}."
            p.terminate()
            return f"Terminated {name} (PID {pid})."
        except Exception as exc:
            return f"Could not terminate PID {pid}: {exc}"

    def tool_network_info(self) -> str:
        local_ip = "Unknown"
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            local_ip = s.getsockname()[0]
            s.close()
        except Exception:
            pass
        ssid, pub_ip = "", ""
        if os.name == "nt":
            try:
                out = subprocess.check_output(["netsh", "wlan", "show", "interfaces"], timeout=2.0, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), text=True, errors="ignore")
                m = re.search(r"^\s*SSID\s*:\s*(.+)$", out, flags=re.MULTILINE)
                if m:
                    ssid = m.group(1).strip()
            except Exception:
                pass
        try:
            with urllib.request.urlopen("https://api.ipify.org", timeout=3) as r:
                pub_ip = r.read().decode("utf-8").strip()
        except Exception:
            pass
        parts = [f"Local IP: {local_ip}"] + ([f"Wi-Fi: {ssid}"] if ssid else []) + ([f"Public IP: {pub_ip}"] if pub_ip else [])
        return " | ".join(parts) + "."

    def tool_get_datetime(self) -> str:
        return datetime.datetime.now().strftime("It's %I:%M %p on %A, %B %d, %Y.")

    def tool_get_weather(self, city: str = "") -> str:
        target = urllib.parse.quote(city.strip()) if city.strip() else ""
        try:
            req = urllib.request.Request(f"https://wttr.in/{target}?format=%l:+%C+%t,+Humidity+%h,+Wind+%w", headers={"User-Agent": "curl/8.0"})
            with urllib.request.urlopen(req, timeout=6) as r:
                return r.read().decode("utf-8", errors="ignore").strip()
        except Exception as exc:
            return f"Weather unavailable: {exc}"

    def tool_crypto_price(self, symbol: str) -> str:
        aliases = {"bitcoin": "BTC", "ethereum": "ETH", "solana": "SOL", "ripple": "XRP", "dogecoin": "DOGE", "optimism": "OP", "toncoin": "TON"}
        sym = aliases.get(symbol.strip().lower(), symbol.strip().upper())
        pair = sym if sym.endswith("USDT") else f"{sym}USDT"
        try:
            with urllib.request.urlopen(urllib.request.Request(f"https://api.binance.com/api/v3/ticker/24hr?symbol={urllib.parse.quote(pair)}", headers={"User-Agent": "Mozilla/5.0"}), timeout=5) as r:
                d = json.loads(r.read().decode("utf-8"))
            p, c = float(d["lastPrice"]), float(d["priceChangePercent"])
            return f"{sym}/USDT: {'$' + f'{p:,.2f}' if p >= 1 else '$' + f'{p:.5f}'} ({'+' if c >= 0 else ''}{c:.2f}% 24h) | H ${float(d['highPrice']):,.2f} / L ${float(d['lowPrice']):,.2f}."
        except Exception:
            try:
                with urllib.request.urlopen(urllib.request.Request(f"https://api.bybit.com/v5/market/tickers?category=linear&symbol={urllib.parse.quote(pair)}", headers={"User-Agent": "Mozilla/5.0"}), timeout=5) as r:
                    item = (json.loads(r.read().decode("utf-8")).get("result", {}).get("list") or [None])[0]
                if item:
                    p, c = float(item["lastPrice"]), float(item.get("price24hPcnt", 0)) * 100.0
                    return f"{sym}/USDT (Bybit): {'$' + f'{p:,.2f}' if p >= 1 else '$' + f'{p:.5f}'} ({'+' if c >= 0 else ''}{c:.2f}% 24h)."
            except Exception:
                pass
        return f"Could not fetch live ticker for '{symbol}'."

    def tool_calculate(self, expression: str) -> str:
        try:
            val = safe_eval_math(expression)
            return f"{expression} = {int(val) if val.is_integer() else round(val, 6)}"
        except Exception as exc:
            return f"Math error: {exc}"

    def tool_convert_currency(self, amount: float, from_currency: str, to_currency: str) -> str:
        fc, tc = from_currency.strip().upper(), to_currency.strip().upper()
        try:
            with urllib.request.urlopen(urllib.request.Request(f"https://open.er-api.com/v6/latest/{urllib.parse.quote(fc)}", headers={"User-Agent": "Mozilla/5.0"}), timeout=6) as r:
                rate = (json.loads(r.read().decode("utf-8")).get("rates") or {}).get(tc)
            if not rate:
                return f"Currency code '{tc}' not found."
            return f"{amount:,.2f} {fc} = {float(amount) * float(rate):,.2f} {tc} (1 {fc} = {rate:.4f} {tc})."
        except Exception as exc:
            return f"Currency conversion failed: {exc}"

    def tool_list_open_windows(self) -> str:
        wins = [t for _, t in win32_list_windows()[:14]]
        return "Open windows:\n" + "\n".join(f"- {w}" for w in wins) if wins else "No visible windows."

    def tool_focus_window(self, keyword: str) -> str:
        wins = win32_list_windows()
        if not wins:
            return f"No open window matching '{keyword}'."
        best_title = fuzzy_best_match(keyword, [t for _, t in wins], cutoff=68)
        if best_title:
            for hwnd, t in wins:
                if t == best_title:
                    win32_focus_window_by_hwnd(hwnd)
                    return f"Switched to {t}."
        return f"No open window matching '{keyword}'."

    def tool_open_bluetooth_settings(self) -> str:
        if os.name == "nt":
            os.startfile("ms-settings:bluetooth")
        return "Opened Bluetooth settings."

    def tool_switch_persona(self, persona: str) -> str:
        personas = self.get_config().get("personas") or DEFAULT_PERSONAS
        key = persona.strip().upper()
        match = next((k for k in personas if k == key or key in k), None)
        if not match:
            for k, sp in personas.items():
                if persona.strip().lower() in [str(w).lower() for w in sp.get("wake_words", [])]:
                    match = k
                    break
        if not match:
            return f"Unknown persona '{persona}'. Available: {', '.join(personas.keys())}."
        self.switch_persona_cb(match)
        return personas[match].get("greeting", f"{match} active.")

    def tool_set_skill_style(self, style: str) -> str:
        key = style.strip().upper()
        match = next((k for k in SKILL_STYLES if k == key or key in k), None)
        if not match:
            return f"Unknown skill style '{style}'."
        self.switch_skill_cb(match)
        return f"Skill style set to {match}."

    def tool_open_app(self, app_name: str) -> str:
        apps = self.get_all_apps_map()
        match = fuzzy_best_match(app_name, list(apps.keys()), cutoff=74)
        if not match:
            return f"App '{app_name}' not found. Add it in Apps tab."
        target = apps[match]
        try:
            if target.startswith("shell:AppsFolder\\"):
                subprocess.Popen(["explorer.exe", target], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            elif target.startswith(("http://", "https://")) or target.endswith(":") or os.path.exists(target):
                os.startfile(target) if os.name == "nt" else webbrowser.open(target)
            else:
                subprocess.Popen(target, shell=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return f"Opened {match}."
        except Exception as exc:
            return f"Couldn't open {match}: {exc}"

    def tool_close_app(self, app_name: str) -> str:
        key = app_name.lower().strip().replace(".exe", "")
        if len(key) < 2:
            return "Specify which app to close."
        target = {"vscode": "code", "vs code": "code", "edge": "msedge", "task manager": "taskmgr", "terminal": "windowsterminal"}.get(key, key)
        killed = 0
        for proc in psutil.process_iter(["name"]):
            try:
                pn = (proc.info.get("name") or "").lower()
                if pn in PROTECTED_PROCESSES:
                    continue
                if target == pn.replace(".exe", "") or target in pn:
                    proc.terminate()
                    killed += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return f"Closed {app_name}." if killed else f"No running app matching '{app_name}'."

    def tool_run_routine(self, routine_name: str) -> str:
        routines = self.get_config().get("routines", {})
        match = fuzzy_best_match(routine_name, list(routines.keys()), cutoff=74)
        if not match:
            return f"Routine '{routine_name}' not found."
        r, done = routines[match], []
        if r.get("persona") in (self.get_config().get("personas") or DEFAULT_PERSONAS):
            self.switch_persona_cb(r["persona"])
            done.append(f"AI:{r['persona']}")
        if r.get("skill_style") in SKILL_STYLES:
            self.switch_skill_cb(r["skill_style"])
        for app in r.get("apps", []):
            self.tool_open_app(app)
            done.append(app)
        for url in r.get("urls", []):
            self.tool_open_url(url)
            done.append(url)
        if r.get("volume") is not None:
            self.tool_set_volume(level=int(r["volume"]))
            done.append(f"vol {r['volume']}%")
        if r.get("brightness") is not None:
            self.tool_set_brightness(level=int(r["brightness"]))
            done.append(f"bright {r['brightness']}%")
        if r.get("timer_min") and int(r["timer_min"]) > 0:
            self.tool_set_timer(seconds=int(r["timer_min"]) * 60, label=match.title())
            done.append(f"{r['timer_min']}m timer")
        return f"Activated {match}: " + (", ".join(done) if done else "ready.")

    def tool_open_folder(self, folder: str) -> str:
        home = Path.home()
        p = {"desktop": home / "Desktop", "downloads": home / "Downloads", "documents": home / "Documents", "pictures": home / "Pictures", "music": home / "Music", "videos": home / "Videos"}.get(folder.lower().strip(), Path(folder))
        if not p.exists():
            return f"Folder not found: {p}"
        if os.name == "nt":
            os.startfile(str(p))
        return f"Opened {p.name}."

    def tool_open_url(self, url: str) -> str:
        clean = url.strip()
        webbrowser.open(clean if clean.startswith(("http://", "https://")) else "https://" + clean)
        return f"Opened {clean}."

    def tool_search_web(self, query: str, engine: str = "google") -> str:
        q = urllib.parse.quote(query)
        urls = {"google": f"https://www.google.com/search?q={q}", "youtube": f"https://www.youtube.com/results?search_query={q}", "github": f"https://github.com/search?q={q}"}
        webbrowser.open(urls.get(engine.lower(), urls["google"]))
        return f"Opened {engine} search for '{query}'."

    def tool_play_youtube(self, query: str) -> str:
        search_url = f"https://www.youtube.com/results?search_query={urllib.parse.quote(query)}"
        try:
            with urllib.request.urlopen(urllib.request.Request(search_url, headers={"User-Agent": "Mozilla/5.0"}), timeout=6) as r:
                m = re.search(r'"videoId":"([A-Za-z0-9_-]{11})"', r.read().decode("utf-8", errors="ignore"))
            if m:
                webbrowser.open(f"https://www.youtube.com/watch?v={m.group(1)}")
                return f"Playing '{query}' on YouTube."
        except Exception:
            pass
        webbrowser.open(search_url)
        return f"Opened YouTube search for '{query}'."

    def tool_web_lookup(self, query: str) -> str:
        try:
            with urllib.request.urlopen(urllib.request.Request(f"https://html.duckduckgo.com/html/?q={urllib.parse.quote(query)}", headers={"User-Agent": "Mozilla/5.0"}), timeout=8) as r:
                page = r.read().decode("utf-8", errors="ignore")
            titles = re.findall(r'class="result__a"[^>]*>(.*?)</a>', page, flags=re.DOTALL)
            snips = re.findall(r'class="result__snippet"[^>]*>(.*?)</a>', page, flags=re.DOTALL)
            out = [f"- {html.unescape(re.sub(r'<.*?>', '', t)).strip()}: {html.unescape(re.sub(r'<.*?>', '', s)).strip()}" for t, s in zip(titles[:4], snips[:4])]
            return "\n".join(out) if out else "No web results found."
        except Exception as exc:
            return f"Web lookup failed: {exc}"

    def tool_set_volume(self, level: int | None = None, mute: bool | None = None) -> str:
        if not HAS_PYCAW:
            return "Install pycaw & comtypes for volume control."
        comtypes.CoInitialize()
        try:
            device = AudioUtilities.GetSpeakers()
            volume = device.EndpointVolume if hasattr(device, "EndpointVolume") else device.Activate(IAudioEndpointVolume._iid_, comtypes.CLSCTX_ALL, None).QueryInterface(IAudioEndpointVolume)
            parts = []
            if mute is not None:
                volume.SetMute(1 if mute else 0, None)
                parts.append("muted" if mute else "unmuted")
            if level is not None:
                clamped = max(0, min(100, int(level)))
                if hasattr(device, "volume_percent"):
                    device.volume_percent = clamped
                else:
                    volume.SetMasterVolumeLevelScalar(clamped / 100.0, None)
                parts.append(f"volume {clamped}%")
            return "Audio: " + ", ".join(parts) + "." if parts else "No change requested."
        except Exception as exc:
            return f"Volume error: {exc}"
        finally:
            comtypes.CoUninitialize()

    def tool_set_brightness(self, level: int) -> str:
        if not HAS_BRIGHTNESS:
            return "Install screen-brightness-control for brightness."
        clamped = max(10, min(100, int(level)))
        try:
            sbc.set_brightness(clamped)
            return f"Brightness set to {clamped}%."
        except Exception as exc:
            return f"Brightness error: {exc}"

    def tool_media_control(self, action: str) -> str:
        vk = {"play_pause": 0xB3, "next": 0xB0, "previous": 0xB1}.get(action)
        if not vk:
            return f"Unknown media action: {action}"
        send_hotkey(vk)
        return f"Media: {action.replace('_', ' ')}."

    def tool_window_control(self, action: str) -> str:
        combos = {
            "show_desktop": (0x5B, ord("D")), "switch_window": (0x12, 0x09),
            "new_tab": (0x11, ord("T")), "close_tab": (0x11, ord("W")),
            "close_window": (0x12, 0x73), "snap_left": (0x5B, 0x25),
            "snap_right": (0x5B, 0x27), "maximize": (0x5B, 0x26),
            "minimize": (0x5B, 0x28), "undo": (0x11, ord("Z")),
            "copy": (0x11, ord("C")), "paste": (0x11, ord("V")),
        }
        keys = combos.get(action)
        if not keys:
            return f"Unknown window action: {action}"
        send_hotkey(*keys)
        return f"Done: {action.replace('_', ' ')}."

    def tool_type_text(self, text: str) -> str:
        if not text:
            return "Nothing to type."
        prev = win32_get_clipboard()
        if not win32_set_clipboard(text):
            return "Clipboard unavailable."
        time.sleep(0.08)
        send_hotkey(0x11, ord("V"))
        time.sleep(0.08)
        if prev:
            win32_set_clipboard(prev)
        return f"Typed {len(text)} chars."

    def tool_send_whatsapp(self, contact: str, message: str) -> str:
        raw_phone = self.get_config().get("contacts", {}).get(contact.strip().lower(), "")
        digits = re.sub(r"[^\d]", "", raw_phone or contact)
        if len(digits) == 10:
            digits = "91" + digits
        if len(digits) < 10:
            return f"No phone number saved for '{contact}'."
        enc = urllib.parse.quote(message)
        try:
            os.startfile(f"whatsapp://send?phone={digits}&text={enc}") if os.name == "nt" else webbrowser.open(f"https://wa.me/{digits}?text={enc}")
            return f"Opened WhatsApp chat for {contact}."
        except Exception:
            webbrowser.open(f"https://wa.me/{digits}?text={enc}")
            return f"Opened WhatsApp Web for {contact}."

    def tool_take_screenshot(self) -> str:
        if not HAS_VISION:
            return "Install mss & pillow for screenshots."
        desktop = Path.home() / "Desktop"
        fname = (desktop if desktop.exists() else APP_DIR) / f"BRO_Shot_{datetime.datetime.now().strftime('%H%M%S')}.png"
        with mss.mss() as sct:
            raw = sct.grab(sct.monitors[1])
            Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX").save(fname)
        return f"Saved screenshot {fname.name}."

    def tool_analyze_screen(self, question: str) -> str:
        return self.vision_analyze_cb(question)

    def tool_set_timer(self, seconds: int, label: str = "Timer") -> str:
        secs = max(1, min(86400, int(seconds)))
        self.start_timer_cb(secs, label)
        m, s = divmod(secs, 60)
        return f"Timer set for {f'{m}m {s}s' if (secs >= 60 and s) else (f'{m} min' if secs >= 60 else f'{secs}s')} ({label})."

    def tool_set_alarm(self, time_24h: str, label: str = "Alarm") -> str:
        m = re.match(r"^(\d{1,2}):(\d{2})$", time_24h.strip())
        if not m:
            return "Use 24-hour HH:MM format (e.g. 19:30)."
        hh, mm = int(m.group(1)), int(m.group(2))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            return "Invalid time."
        now = datetime.datetime.now()
        target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if target <= now:
            target += datetime.timedelta(days=1)
        alarms = load_alarms()
        alarms.append({"id": uuid.uuid4().hex[:8], "ts": target.timestamp(), "time_str": target.strftime("%I:%M %p"), "label": label.strip() or "Alarm"})
        save_alarms(alarms)
        return f"Alarm set for {target.strftime('%I:%M %p')} ({label})."

    def tool_list_alarms(self) -> str:
        alarms = [a for a in load_alarms() if a.get("ts", 0) > time.time()]
        save_alarms(alarms)
        return "Active alarms:\n" + "\n".join(f"- {a['time_str']}: {a['label']}" for a in alarms) if alarms else "No active alarms."

    def tool_clipboard(self, action: str, text: str = "") -> str:
        if action == "read":
            c = win32_get_clipboard()
            return f"Clipboard: {c[:1800]}" if c else "Clipboard is empty."
        if action == "write":
            win32_set_clipboard(text)
            return "Copied to clipboard."
        return "Invalid clipboard action."

    def tool_manage_notes(self, action: str, content: str = "") -> str:
        notes = json.loads(NOTES_PATH.read_text(encoding="utf-8")) if NOTES_PATH.exists() else []
        if action == "add":
            if not content.strip():
                return "Empty note ignored."
            notes.append({"time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"), "text": content.strip()})
            NOTES_PATH.write_text(json.dumps(notes, indent=2, ensure_ascii=False), encoding="utf-8")
            return f"Saved note: {content.strip()}"
        if action == "list":
            return "\n".join(f"{i+1}. [{n['time']}] {n['text']}" for i, n in enumerate(notes)) if notes else "No saved notes."
        if action == "clear":
            NOTES_PATH.write_text("[]", encoding="utf-8")
            return "Cleared all notes."
        return "Invalid notes action."

    def tool_remember_fact(self, fact: str) -> str:
        clean = fact.strip()
        if not clean:
            return "Nothing to remember."
        items = load_memories()
        items.append({"time": datetime.datetime.now().strftime("%Y-%m-%d"), "fact": clean})
        save_memories(items)
        return f"Remembered: {clean}"

    def tool_recall_memory(self) -> str:
        items = load_memories()
        return "\n".join(f"{i+1}. [{m['time']}] {m['fact']}" for i, m in enumerate(items)) if items else "No saved memories."

    def tool_forget_fact(self, keyword: str) -> str:
        kw = keyword.strip().lower()
        items = load_memories()
        kept = [m for m in items if kw not in m.get("fact", "").lower()]
        save_memories(kept)
        rem = len(items) - len(kept)
        return f"Removed {rem} memory item(s) matching '{keyword}'." if rem else f"No memory matching '{keyword}'."

    def tool_find_files(self, keyword: str, folder: str = "all") -> str:
        home = Path.home()
        dirs = {"desktop": [home / "Desktop"], "documents": [home / "Documents"], "downloads": [home / "Downloads"]}.get(folder.lower(), [home / "Desktop", home / "Documents", home / "Downloads"])
        kw, hits = keyword.lower().strip(), []
        for rd in dirs:
            if not rd.exists():
                continue
            for dp, _, fns in os.walk(rd):
                for fn in fns:
                    if kw in fn.lower():
                        hits.append(str(Path(dp) / fn))
                        if len(hits) >= 10:
                            break
                if len(hits) >= 10:
                    break
        return "Found:\n" + "\n".join(hits) if hits else f"No files matching '{keyword}'."

    def tool_read_file_preview(self, path: str) -> str:
        p = Path(path.strip().strip('"'))
        if not p.exists() or not p.is_file():
            return f"File not found: {p}"
        if p.stat().st_size > 2_000_000:
            return f"File too large ({p.stat().st_size // 1024} KB)."
        return f"Preview of {p.name}:\n{p.read_text(encoding='utf-8', errors='ignore')[:2000]}"

    def tool_create_desktop_file(self, filename: str, content: str) -> str:
        safe = re.sub(r'[<>:"/\\|?*]', "_", filename.strip()) or "bro_note.txt"
        if not safe.endswith((".txt", ".md", ".py", ".json", ".csv", ".html")):
            safe += ".txt"
        desktop = Path.home() / "Desktop"
        target = (desktop if desktop.exists() else APP_DIR) / safe
        target.write_text(content, encoding="utf-8")
        return f"Created {target.name} on Desktop."

    def tool_organize_downloads(self) -> str:
        dl = Path.home() / "Downloads"
        if not dl.exists():
            return "Downloads folder not found."
        if not win32_confirm("Sort loose files in Downloads into Images, Documents, Videos, Audio, Archives, Installers?"):
            return "Cancelled."
        cats = {
            "Images": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"},
            "Documents": {".pdf", ".docx", ".doc", ".xlsx", ".csv", ".pptx", ".txt", ".md"},
            "Videos": {".mp4", ".mkv", ".mov", ".avi", ".webm"},
            "Audio": {".mp3", ".wav", ".flac", ".m4a"},
            "Archives": {".zip", ".rar", ".7z", ".tar", ".gz"},
            "Installers": {".exe", ".msi"},
        }
        moved = 0
        for item in dl.iterdir():
            if not item.is_file():
                continue
            ext = item.suffix.lower()
            for fname, exts in cats.items():
                if ext in exts:
                    ddir = dl / fname
                    ddir.mkdir(exist_ok=True)
                    dest = ddir / item.name
                    if not dest.exists():
                        shutil.move(str(item), str(dest))
                        moved += 1
                    break
        return f"Organized {moved} files in Downloads."

    def tool_empty_recycle_bin(self) -> str:
        if os.name != "nt":
            return "Windows only."
        if not win32_confirm("Permanently empty the Windows Recycle Bin?"):
            return "Cancelled."
        ctypes.windll.shell32.SHEmptyRecycleBinW(None, None, 0x01 | 0x02 | 0x04)
        return "Recycle Bin emptied."

    def tool_run_safe_command(self, command: str) -> str:
        cmd = command.strip()
        if not cmd:
            return "Empty command."
        ro = ("ipconfig", "ping ", "tracert ", "nslookup ", "whoami", "hostname", "ollama list", "ollama ps", "python --version", "pip list", "git status", "git log", "systeminfo", "nvidia-smi", "netsh wlan")
        low = cmd.lower()
        safe_ro = any(low.startswith(p) for p in ro) and not any(b in low for b in ("&&", "||", ";", "|", ">", "del ", "rm ", "format"))
        if not safe_ro and not win32_confirm(f"Allow PowerShell command?\n\n{cmd}"):
            return "Command cancelled."
        try:
            out = subprocess.check_output(["powershell", "-NoProfile", "-Command", cmd], timeout=15, stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), text=True, errors="ignore")
            return out.strip()[:1600] or "Command finished."
        except Exception as exc:
            return f"Command error: {exc}"

    def tool_power_action(self, action: str) -> str:
        if action == "lock":
            if os.name == "nt":
                ctypes.windll.user32.LockWorkStation()
            return "Screen locked."
        if action == "sleep":
            if not win32_confirm("Put laptop to sleep?"):
                return "Cancelled."
            subprocess.Popen("rundll32.exe powrprof.dll,SetSuspendState 0,1,0", shell=True)
            return "Putting laptop to sleep."
        if action == "shutdown":
            if not win32_confirm("Shut down laptop now?"):
                return "Cancelled."
            subprocess.Popen(["shutdown", "/s", "/t", "5"])
            return "Shutting down in 5 seconds."
        return "Unsupported power action."
