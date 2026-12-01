"""
BRO_V9 / main.py
Single-Instance 24/7 Daemon:
- Wires Tier 1 Fuzzy Command Engine (commands.py) -> Tier 2 Groq/Gemini Vision -> Tier 3 Ollama (brain.py)
- Streaming sherpa-onnx KWS + Silero VAD + Audio Ducking + Kokoro/Edge TTS (voice.py)
- Server-Sent Events (/api/events) push server (replaces 16 HTTP polls/sec!)
- Floating Transparent Circular Kinetic Orb + Live Mini-Caption Pill beside the orb
- Global Hotkeys (F8 Talk / Finish / Stop, Alt+B Open 4D HUD) & Windows System Tray
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import datetime
import http.server
import json
import math
import os
import queue
import socketserver
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import psutil

from brain import AIBrain, fetch_provider_models
from commands import CommandEngine
from config import (
    APP_DIR,
    DEFAULT_PERSONAS,
    DEFAULT_PORT,
    EDGE_VOICES,
    GEMINI_MODEL_POOL,
    GROQ_MODEL_POOL,
    GROQ_STT_MODELS,
    KOKORO_VOICES,
    PROVIDER_PRESETS,
    SKILL_STYLES,
    create_windows_shortcut,
    get_active_persona,
    get_pythonw_executable,
    is_gpu_heavy_or_fullscreen,
    launch_hud_window,
    list_top_processes_structured,
    load_alarms,
    load_config,
    load_memories,
    read_current_brightness,
    read_current_volume,
    read_gpu_metrics,
    save_alarms,
    save_config,
    save_memories,
    win32_browse_file,
)
from voice import (
    HAS_AUDIO,
    StreamingVoiceEngine,
    VoiceOutput,
    list_input_mics,
    match_persona_wake,
    play_chime,
)

try:
    import tkinter as tk
    HAS_TK = True
except ImportError:
    HAS_TK = False

try:
    from PIL import Image, ImageDraw
    import pystray
    HAS_TRAY = True
except ImportError:
    HAS_TRAY = False


# ==============================================================================
# FLOATING CIRCULAR KINETIC ORB + LIVE MINI-CAPTION PILL OVERLAY
# ==============================================================================
class FloatingOrbOverlay:
    """
    Minimalist transparent circular kinetic orb + auto-hiding 1-line caption pill beside the orb:
    - Shows real-time 'Heard: ... -> ✓ Action' for 3.8s when HUD is closed so you are never blind!
    - Automatically pauses animation at low FPS during fullscreen games.
    """

    TRANSPARENT_KEY = "#010101"

    def __init__(self, runtime: "BroRuntime"):
        self.runtime = runtime
        self._thread: threading.Thread | None = None
        self._visible_req = bool(runtime.config.get("show_floating_orb", True))
        self._stop_flag = False
        self._caption_text = ""
        self._caption_until = 0.0

    def show_caption(self, text: str, duration: float = 3.8) -> None:
        self._caption_text = text[:64]
        self._caption_until = time.time() + duration

    def start(self) -> None:
        if not HAS_TK or os.name != "nt":
            return
        if self._thread and self._thread.is_alive():
            return
        self._stop_flag = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def set_visible(self, visible: bool) -> None:
        self._visible_req = bool(visible)

    def stop(self) -> None:
        self._stop_flag = True

    def _run(self) -> None:
        try:
            root = tk.Tk()
            cur_size = max(84, min(140, int(self.runtime.config.get("orb_size", 98))))
            root.overrideredirect(True)
            root.attributes("-topmost", True)
            root.attributes("-transparentcolor", self.TRANSPARENT_KEY)
            root.configure(bg=self.TRANSPARENT_KEY)

            sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
            ox, oy = self.runtime.config.get("orb_x"), self.runtime.config.get("orb_y")
            if ox is None or oy is None or ox < 0 or oy < 0 or ox > sw - 60 or oy > sh - 60:
                ox, oy = sw - cur_size - 24, sh - cur_size - 74
            root.geometry(f"{cur_size}x{cur_size}+{int(ox)}+{int(oy)}")

            canvas = tk.Canvas(root, width=cur_size, height=cur_size, bg=self.TRANSPARENT_KEY, highlightthickness=0, bd=0, cursor="hand2")
            canvas.pack()

            # Secondary Mini-Caption Pill window positioned neatly to the left of the floating orb
            cap_win = tk.Toplevel(root)
            cap_win.overrideredirect(True)
            cap_win.attributes("-topmost", True)
            cap_win.attributes("-alpha", 0.90)
            cap_win.configure(bg="#0c101b")
            cap_lbl = tk.Label(
                cap_win, text="", bg="#0c101b", fg="#eef2f8",
                font=("Segoe UI", 9, "bold"), padx=12, pady=6,
                highlightthickness=1, highlightbackground="#38bdf8",
            )
            cap_lbl.pack()
            cap_win.withdraw()

            menu = tk.Menu(root, tearoff=0, bg="#0f111a", fg="#eef1f7", activebackground="#38bdf8", activeforeground="#060911")
            menu.add_command(label="Talk Now (F8)", command=self.runtime.trigger_talk)
            menu.add_command(label="See Screen", command=lambda: self.runtime.dispatch_chat("see screen"))
            menu.add_separator()
            for pk in ("JARVIS", "ULTRON", "VISION", "BRO", "CUSTOM"):
                menu.add_command(label=f"Switch -> {pk}", command=lambda k=pk: self.runtime.set_persona(k, greet=True))
            menu.add_separator()
            menu.add_command(label="Re-Sync Bluetooth / Mic", command=lambda: self.runtime.voice.restart(True))
            menu.add_command(label="Open 4D HUD (Alt+B)", command=self.runtime.open_hud)
            menu.add_command(label="Hide Floating Orb", command=self._hide_from_menu)
            menu.add_command(label="Quit Daemon", command=self.runtime.shutdown)

            drag = {"x": 0, "y": 0, "moved": False}
            def _press(e): drag.update(x=e.x, y=e.y, moved=False)
            def _motion(e):
                if abs(e.x - drag["x"]) + abs(e.y - drag["y"]) > 4:
                    drag["moved"] = True
                root.geometry(f"+{root.winfo_x() + e.x - drag['x']}+{root.winfo_y() + e.y - drag['y']}")
            def _release(_e):
                if drag["moved"]:
                    self.runtime.config["orb_x"], self.runtime.config["orb_y"] = root.winfo_x(), root.winfo_y()
                    save_config(self.runtime.config)
                else:
                    self.runtime.trigger_talk()

            canvas.bind("<ButtonPress-1>", _press)
            canvas.bind("<B1-Motion>", _motion)
            canvas.bind("<ButtonRelease-1>", _release)
            canvas.bind("<Double-Button-1>", lambda _e: self.runtime.open_hud())
            canvas.bind("<Button-3>", lambda e: (menu.tk_popup(e.x_root, e.y_root), menu.grab_release()))

            anim = {"t": 0.0, "lvl": 0.0, "shown": True, "size": cur_size, "cap_shown": False}

            def _tick():
                if self._stop_flag or self.runtime.closing:
                    try:
                        root.destroy()
                    except Exception:
                        pass
                    return

                if self._visible_req and not anim["shown"]:
                    root.deiconify()
                    root.attributes("-topmost", True)
                    anim["shown"] = True
                elif not self._visible_req and anim["shown"]:
                    root.withdraw()
                    cap_win.withdraw()
                    anim["shown"] = False
                    anim["cap_shown"] = False

                if not anim["shown"]:
                    root.after(250, _tick)
                    return

                # Mini-Caption Pill auto-show/hide
                now = time.time()
                pkey, pspec = get_active_persona(self.runtime.config)
                if now < self._caption_until and self._caption_text:
                    cap_lbl.config(text=self._caption_text, highlightbackground=pspec["primary"])
                    cap_win.update_idletasks()
                    cw = cap_lbl.winfo_reqwidth()
                    ch = cap_lbl.winfo_reqheight()
                    rx_pos, ry_pos = root.winfo_x(), root.winfo_y()
                    cx_pos = rx_pos - cw - 10 if rx_pos > cw + 20 else rx_pos + anim["size"] + 10
                    cy_pos = ry_pos + (anim["size"] - ch) // 2
                    cap_win.geometry(f"+{cx_pos}+{cy_pos}")
                    if not anim["cap_shown"]:
                        cap_win.deiconify()
                        cap_win.attributes("-topmost", True)
                        anim["cap_shown"] = True
                elif anim["cap_shown"]:
                    cap_win.withdraw()
                    anim["cap_shown"] = False

                want_sz = max(84, min(140, int(self.runtime.config.get("orb_size", 98))))
                if want_sz != anim["size"]:
                    anim["size"] = want_sz
                    canvas.config(width=want_sz, height=want_sz)
                    root.geometry(f"{want_sz}x{want_sz}+{root.winfo_x()}+{root.winfo_y()}")

                sz = anim["size"]
                cx = cy = sz / 2.0
                scale = sz / 100.0
                st = self.runtime.state_key
                anim["lvl"] = anim["lvl"] * 0.70 + self.runtime.audio_level * 0.30
                lvl = anim["lvl"]
                spd_mul = max(0.3, min(2.0, float(self.runtime.config.get("anim_speed", 1.0))))
                anim["t"] += (0.13 if st == "THINKING" else (0.095 if st in {"LISTENING", "SPEAKING"} else 0.036)) * spd_mul
                t = anim["t"]

                if st == "LISTENING":
                    pri, sec, inner_bg = "#f59e0b", pspec["primary"], "#1c1308"
                elif st == "THINKING":
                    pri, sec, inner_bg = "#a78bfa", pspec["primary"], "#130f24"
                elif st == "SPEAKING":
                    pri, sec, inner_bg = pspec["accent"], pspec["primary"], "#0d1522"
                elif st == "ERROR":
                    pri, sec, inner_bg = "#f87171", "#991b1b", "#240a0d"
                else:
                    pri, sec, inner_bg = pspec["primary"], pspec["secondary"], "#0b0d14"

                canvas.delete("all")
                r_shell = 38.0 * scale
                if lvl > 0.05 or st in {"LISTENING", "SPEAKING"}:
                    r_halo = r_shell + (2.5 + lvl * 7.5) * scale
                    canvas.create_oval(cx - r_halo, cy - r_halo, cx + r_halo, cy + r_halo, outline=pri, width=1.4)
                canvas.create_oval(cx - r_shell, cy - r_shell, cx + r_shell, cy + r_shell, fill="#090b12", outline="#232838", width=1.5)

                r_arc = 35.0 * scale
                tmr = self.runtime.active_timer
                if tmr and tmr.get("total", 0) > 0:
                    frac = max(0.02, min(1.0, (tmr["end"] - now) / float(tmr["total"])))
                    canvas.create_arc(cx - r_arc, cy - r_arc, cx + r_arc, cy + r_arc, start=90, extent=-360.0 * frac, style="arc", outline="#f59e0b", width=3.0)
                else:
                    d1 = (t * 56.0) % 360.0
                    for k in range(2):
                        canvas.create_arc(cx - r_arc, cy - r_arc, cx + r_arc, cy + r_arc, start=d1 + k * 180.0, extent=110.0, style="arc", outline=pri, width=2.2)

                r_mid = 26.5 * scale
                d2 = (-t * 82.0) % 360.0
                for k in range(3):
                    canvas.create_arc(cx - r_mid, cy - r_mid, cx + r_mid, cy + r_mid, start=d2 + k * 120.0, extent=58.0, style="arc", outline=sec, width=1.6)
                ang_s = math.radians(-d2)
                sx, sy = cx + math.cos(ang_s) * r_mid, cy + math.sin(ang_s) * r_mid
                canvas.create_oval(sx - 2.2, sy - 2.2, sx + 2.2, sy + 2.2, fill="#ffffff", outline=pri, width=1)

                r_in = (17.5 + lvl * 3.5 + math.sin(t * 2.2) * 0.7) * scale
                canvas.create_oval(cx - r_in, cy - r_in, cx + r_in, cy + r_in, fill=inner_bg, outline=pri, width=1.5)

                if tmr and tmr.get("total", 0) > 0:
                    rem_s = max(0, int(round(tmr["end"] - now)))
                    mm, ss = divmod(rem_s, 60)
                    canvas.create_text(cx, cy, text=f"{mm:02d}:{ss:02d}", fill="#f59e0b", font=("Consolas", 9, "bold"))
                else:
                    r_g = (11.0 + lvl * 2.5) * scale
                    canvas.create_oval(cx - r_g, cy - r_g, cx + r_g, cy + r_g, fill=pri, outline="#ffffff", width=1)
                    lbl_ch = (pspec.get("display") or pkey).replace(".", "")[0]
                    canvas.create_text(cx, cy, text=lbl_ch, fill="#06080f", font=("Segoe UI", max(8, int(10 * scale)), "bold"))

                # Slow tick smoothly during idle fullscreen games to save CPU
                delay = 140 if (st == "ONLINE" and self.runtime.gpu_guard_active) else 45
                root.after(delay, _tick)

            root.after(45, _tick)
            root.mainloop()
        except Exception:
            pass

    def _hide_from_menu(self) -> None:
        self._visible_req = False
        self.runtime.config["show_floating_orb"] = False
        save_config(self.runtime.config)
        self.runtime.notify_state_changed()


# ==============================================================================
# MASTER RUNTIME (TIER 1 -> TIER 2 -> TIER 3 + SSE BROADCASTER)
# ==============================================================================
class BroRuntime:
    def __init__(self, port: int = DEFAULT_PORT):
        self.port = port
        self.config = load_config()
        self.busy = False
        self.closing = False
        self.gpu_guard_active = False
        self.state_key = "ONLINE"
        self.status_text = "Initializing V9 engines..."
        self.audio_level = 0.0
        self.heard_text = "—"
        self.heard_active = False
        self.heard_reason = "Ready"
        self.active_timer: dict[str, Any] | None = None
        self.telemetry: dict[str, Any] = {
            "cpu": 0, "ram": 0, "ram_gb": "0G", "gpu": 0, "gpu_txt": "N/A",
            "bat": 100, "bat_txt": "AC", "vol": read_current_volume(), "bri": read_current_brightness(),
        }
        self.top_processes: list[dict[str, Any]] = []
        self.cached_mics: list[dict[str, Any]] = list_input_mics(False)
        self.messages: list[dict[str, Any]] = []
        self._msg_seq = 0
        self._msg_rev = 0
        self._state_rev = 0
        self._state_lock = threading.Lock()
        self._cmd_q: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=4)
        self._hotkey_restart = threading.Event()
        self._sse_clients = 0
        self.tray_icon = None
        self.orb = FloatingOrbOverlay(self)
        self.available_models: list[str] = list(
            PROVIDER_PRESETS.get(self.config.get("provider", "hybrid"), {}).get("models", GROQ_MODEL_POOL)
        )

        # Wire modular engines
        self.tts = VoiceOutput(lambda: self.config, on_level=self._set_audio_level)
        self.brain = AIBrain(get_config=lambda: self.config, exec_tool_cb=self._exec_tool_proxy)
        self.commands = CommandEngine(
            get_config=lambda: self.config,
            start_timer_cb=self.start_timer,
            switch_persona_cb=lambda pk: self.set_persona(pk, greet=False),
            switch_skill_cb=self.set_skill_style,
            vision_analyze_cb=self.brain.analyze_screen,
        )
        self.voice = StreamingVoiceEngine(
            get_config=lambda: self.config,
            is_paused=lambda: self.busy or self.tts.is_speaking,
            on_level=self._set_audio_level,
            on_heard=self._set_heard,
            on_persona_wake=lambda pk: self.set_persona(pk, greet=False),
            on_text_command=self._on_voice_text,
            on_audio_command=self._on_voice_audio,
            on_status=self._set_status,
        )

        threading.Thread(target=self._command_consumer, daemon=True).start()

        _, pspec = get_active_persona(self.config)
        self._push_message(
            pspec["display"],
            f"{pspec['greeting']} V9 Architecture active: Tier 1 <20ms fuzzy local execution, "
            f"streaming wake detection, Silero VAD, audio ducking, and auto-failover to Groq / Gemini Vision.",
            meta="V9 ONLINE",
        )

    def _exec_tool_proxy(self, name: str, args: Any) -> str:
        return self.commands.exec_tool(name, args)

    def notify_state_changed(self) -> None:
        self._state_rev += 1

    def start_background_services(self, enable_voice: bool = True, enable_hotkeys: bool = True, enable_tray: bool = True, enable_orb: bool = True) -> None:
        # Zero-setup Windows app discovery (Start Menu + Desktop + Microsoft Store UWP)
        self.commands.index_installed_apps_async()
        if enable_voice and HAS_AUDIO:
            self.voice.start()
        if enable_orb and HAS_TK and os.name == "nt":
            self.orb.start()
        if enable_hotkeys and os.name == "nt":
            self._start_global_hotkeys()
        if enable_tray and HAS_TRAY and os.name == "nt":
            self._setup_tray()
        threading.Thread(target=self._telemetry_loop, daemon=True).start()
        threading.Thread(target=self._timer_alarm_loop, daemon=True).start()
        if self.config.get("startup_greeting", True):
            _, pspec = get_active_persona(self.config)
            threading.Thread(target=lambda: self.tts.speak(pspec["greeting"]), daemon=True).start()

    def _set_audio_level(self, lvl: float) -> None:
        self.audio_level = max(0.0, min(1.0, float(lvl)))

    def _set_heard(self, text: str, active: bool, reason: str = "") -> None:
        self.heard_text = text[:140]
        self.heard_active = active
        self.heard_reason = reason
        if active and text:
            self.orb.show_caption(f"🎙 {text}")
        self.notify_state_changed()

    def _set_status(self, state_key: str, text: str) -> None:
        self.state_key = state_key
        self.status_text = text

    def _push_message(self, speaker: str, text: str, is_error: bool = False, meta: str = "") -> int:
        with self._state_lock:
            self._msg_seq += 1
            self._msg_rev += 1
            self._state_rev += 1
            self.messages.append({
                "id": self._msg_seq, "speaker": speaker, "text": text,
                "error": is_error, "meta": meta, "time": datetime.datetime.now().strftime("%H:%M"),
            })
            if len(self.messages) > 50:
                self.messages = self.messages[-40:]
            return self._msg_seq

    def _update_msg(self, msg_id: int, append_tok: str = "", meta: str | None = None) -> None:
        with self._state_lock:
            for m in reversed(self.messages):
                if m["id"] == msg_id:
                    if append_tok:
                        m["text"] += append_tok
                    if meta is not None:
                        m["meta"] = meta
                    self._msg_rev += 1
                    self._state_rev += 1
                    break

    def start_timer(self, seconds: int, label: str) -> None:
        self.active_timer = {"end": time.time() + seconds, "total": seconds, "label": label}
        self.notify_state_changed()

    def cancel_timer(self) -> None:
        self.active_timer = None
        self.notify_state_changed()

    def set_persona(self, persona_key: str, greet: bool = False) -> None:
        personas = self.config.get("personas") or DEFAULT_PERSONAS
        if persona_key not in personas:
            return
        changed = self.config.get("active_persona") != persona_key
        self.config["active_persona"] = persona_key
        save_config(self.config)
        if changed:
            play_chime("mode", self.config.get("sound_fx", True))
        self.voice.set_ready_status()
        self.notify_state_changed()
        if greet:
            pspec = personas[persona_key]
            self.orb.show_caption(f"● {pspec['display']} online")
            self._push_message(pspec["display"], pspec["greeting"], meta="PERSONA ACTIVE")
            threading.Thread(target=lambda: self.tts.speak(pspec["greeting"], persona_override=pspec), daemon=True).start()

    def set_skill_style(self, style: str) -> None:
        if style in SKILL_STYLES:
            self.config["skill_style"] = style
            save_config(self.config)
            play_chime("mode", self.config.get("sound_fx", True))
            self.notify_state_changed()

    def set_listen_mode(self, mode: str) -> None:
        if mode in {"active", "wake", "push"}:
            self.config["listen_mode"] = mode
            save_config(self.config)
            self.voice.restart(False)
            self.voice.set_ready_status()
            self.notify_state_changed()

    def toggle_orb(self) -> bool:
        now = not bool(self.config.get("show_floating_orb", True))
        self.config["show_floating_orb"] = now
        save_config(self.config)
        self.orb.set_visible(now)
        self.notify_state_changed()
        return now

    def trigger_talk(self) -> None:
        if self.tts.is_speaking:
            self.tts.stop()
            self.voice.ducker.restore()
            self.voice.set_ready_status()
            return
        self.voice.trigger_direct_talk(15.0)

    def clear_chat(self) -> None:
        self.tts.stop()
        self.brain.reset_memory()
        with self._state_lock:
            self.messages.clear()
            self._msg_rev += 1
            self._state_rev += 1
        _, pspec = get_active_persona(self.config)
        self._push_message(pspec["display"], "Chat cleared. Long-term memories & alarms remain active.")

    def _on_voice_text(self, text: str, raw_wav: bytes | None) -> None:
        if text.lower().strip() in {"stop", "shut up", "quiet", "be quiet", "chup", "band karo"}:
            self.tts.stop()
            self.voice.ducker.restore()
            return
        self.dispatch_chat(text, raw_wav=raw_wav)

    def _on_voice_audio(self, wav_bytes: bytes) -> None:
        self.tts.stop()
        try:
            self._cmd_q.put_nowait(("audio", wav_bytes))
        except queue.Full:
            pass

    def dispatch_chat(self, user_text: str, raw_wav: bytes | None = None) -> None:
        txt = user_text.strip()
        if not txt:
            return
        self.tts.stop()
        try:
            self._cmd_q.put_nowait(("text", (txt, raw_wav)))
        except queue.Full:
            pass

    # --- 3-Tier Execution Pipeline (Tier 1 <20ms -> Highlight-to-Ask -> Tier 2 Groq/Gemini -> Tier 3 Ollama) ---
    def _command_consumer(self) -> None:
        while not self.closing:
            try:
                kind, payload = self._cmd_q.get(timeout=0.3)
            except queue.Empty:
                continue
            self.busy = True
            stream_id: int | None = None
            try:
                if kind == "text":
                    user_text, raw_wav = payload
                    mp, rem = match_persona_wake(user_text, self.config)
                    if mp:
                        self.set_persona(mp, greet=False)
                        if rem and rem != "__WAKE_ONLY__":
                            user_text = rem
                    payload = (user_text, raw_wav)

                _, pspec = get_active_persona(self.config)
                speaker_name = pspec["display"]

                def _tok(t: str):
                    nonlocal stream_id
                    if stream_id is None:
                        stream_id = self._push_message(speaker_name, t)
                    else:
                        self._update_msg(stream_id, append_tok=t)

                if kind == "audio":
                    self._push_message("YOU", "[Voice Command]")
                    reply = self.brain.ask_audio(payload, status_cb=self._set_status, token_cb=_tok)
                    badge = self.brain.last_engine_badge
                else:
                    user_text, raw_wav = payload
                    self._push_message("YOU", user_text)
                    t0 = time.time()

                    # TIER 1: Pure Python Fuzzy + Compound Command Router (<20ms, $0, 100% offline!)
                    tier1_reply = self.commands.try_tier1(user_text)
                    if tier1_reply is not None:
                        ms = max(1, int((time.time() - t0) * 1000))
                        self.brain.record_tier1_exchange(user_text, tier1_reply)
                        badge = self.brain.last_engine_badge if self.brain.last_engine_badge.startswith(("GEMINI VISION", "OLLAMA VISION")) else f"TIER-1 LOCAL · {ms}ms"
                        reply = tier1_reply
                    else:
                        # Highlight-to-Ask check ("explain this" / "fix this" / "define this")
                        hl_prompt = self.commands.check_highlight_to_ask(user_text)
                        effective_prompt = hl_prompt if hl_prompt else user_text
                        # TIER 2 -> TIER 3 Auto-Failover
                        reply = self.brain.ask(effective_prompt, status_cb=self._set_status, token_cb=_tok, raw_wav=raw_wav)
                        badge = self.brain.last_engine_badge

                _, pspec_after = get_active_persona(self.config)
                if stream_id is None:
                    self._push_message(pspec_after["display"], reply, meta=badge)
                else:
                    self._update_msg(stream_id, meta=badge)

                # Show instant feedback caption next to floating orb!
                self.orb.show_caption(f"✓ {reply[:58]}", duration=4.0)

                if self.config.get("tts_enabled", True):
                    self._set_status("SPEAKING", f"{pspec_after['display']} speaking...")
                    self.tts.speak(reply, persona_override=pspec_after)

                self.voice.open_followup_window()
                self.voice.set_ready_status()
            except Exception as exc:
                self._push_message("ERROR", str(exc), is_error=True)
                self._set_status("ERROR", "Error — check Console")
                self.orb.show_caption(f"⚠ {str(exc)[:54]}", duration=4.0)
            finally:
                self.voice.ducker.restore()
                self.busy = False
                self.notify_state_changed()

    def _telemetry_loop(self) -> None:
        while not self.closing:
            try:
                self.gpu_guard_active = is_gpu_heavy_or_fullscreen()
                if self._sse_clients > 0:
                    cpu = int(round(psutil.cpu_percent(interval=0.2)))
                    ram = psutil.virtual_memory()
                    bat = psutil.sensors_battery()
                    gpu_u, gpu_txt, _ = read_gpu_metrics()
                    self.telemetry = {
                        "cpu": cpu, "ram": int(round(ram.percent)),
                        "ram_gb": f"{ram.used / 1024**3:.1f}/{ram.total / 1024**3:.0f}G",
                        "gpu": gpu_u, "gpu_txt": gpu_txt,
                        "bat": int(round(bat.percent)) if bat else 100,
                        "bat_txt": f"{bat.percent:.0f}%{'+' if bat.power_plugged else ''}" if bat else "AC",
                        "vol": read_current_volume(), "bri": read_current_brightness(),
                    }
                    self.top_processes = list_top_processes_structured(8)
                    self.notify_state_changed()
                    time.sleep(2.4)
                else:
                    time.sleep(2.5)
            except Exception:
                time.sleep(2.5)

    def _timer_alarm_loop(self) -> None:
        while not self.closing:
            now = time.time()
            _, pspec = get_active_persona(self.config)
            if self.active_timer and now >= self.active_timer["end"]:
                lbl = self.active_timer["label"]
                self.active_timer = None
                play_chime("timer", self.config.get("sound_fx", True))
                msg = f"Timer complete: {lbl}"
                self.orb.show_caption(f"⏰ {msg}", duration=5.0)
                self._push_message(pspec["display"], msg, meta="TIMER")
                threading.Thread(target=lambda m=msg, ps=pspec: self.tts.speak(m, persona_override=ps), daemon=True).start()

            alarms = load_alarms()
            due = [a for a in alarms if a.get("ts", 0) <= now]
            if due:
                save_alarms([a for a in alarms if a.get("ts", 0) > now])
                for a in due:
                    play_chime("timer", self.config.get("sound_fx", True))
                    msg = f"Alarm ({a.get('time_str', '')}): {a.get('label', 'Reminder')}"
                    self.orb.show_caption(f"⏰ {msg}", duration=5.0)
                    self._push_message(pspec["display"], msg, meta="ALARM")
                    threading.Thread(target=lambda m=msg, ps=pspec: self.tts.speak(m, persona_override=ps), daemon=True).start()
            time.sleep(0.6)

    def open_hud(self) -> None:
        launch_hud_window(f"http://127.0.0.1:{self.port}/")

    def _start_global_hotkeys(self) -> None:
        vk_map = {"F8": 0x77, "F9": 0x78, "F10": 0x79}
        def _loop():
            u32 = ctypes.windll.user32
            msg = ctypes.wintypes.MSG()
            while not self.closing:
                self._hotkey_restart.clear()
                u32.RegisterHotKey(None, 1, 0x0001, 0x42)  # Alt+B
                u32.RegisterHotKey(None, 2, 0, vk_map.get(self.config.get("talk_hotkey", "F8"), 0x77))
                try:
                    while not self.closing and not self._hotkey_restart.is_set():
                        if u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                            if msg.message == 0x0312:
                                self.open_hud() if msg.wParam == 1 else self.trigger_talk()
                        else:
                            time.sleep(0.04)
                finally:
                    u32.UnregisterHotKey(None, 1)
                    u32.UnregisterHotKey(None, 2)
        threading.Thread(target=_loop, daemon=True).start()

    def _setup_tray(self) -> None:
        img = Image.new("RGB", (64, 64), "#060911")
        d = ImageDraw.Draw(img)
        d.ellipse((6, 6, 58, 58), outline="#38bdf8", width=5)
        d.ellipse((20, 20, 44, 44), fill="#38bdf8", outline="#ffffff")
        menu = pystray.Menu(
            pystray.MenuItem("Open 4D HUD (Alt+B)", lambda: self.open_hud(), default=True),
            pystray.MenuItem("Talk Now (F8)", lambda: self.trigger_talk()),
            pystray.MenuItem("Switch -> J.A.R.V.I.S.", lambda: self.set_persona("JARVIS", greet=True)),
            pystray.MenuItem("Switch -> U.L.T.R.O.N.", lambda: self.set_persona("ULTRON", greet=True)),
            pystray.MenuItem("Switch -> V.I.S.I.O.N.", lambda: self.set_persona("VISION", greet=True)),
            pystray.MenuItem("Switch -> B.R.O.", lambda: self.set_persona("BRO", greet=True)),
            pystray.MenuItem("Re-Sync Mic / Earbuds", lambda: self.voice.restart(True)),
            pystray.MenuItem("Show / Hide Floating Orb", lambda: self.toggle_orb()),
            pystray.MenuItem("Quit Daemon", lambda: self.shutdown()),
        )
        self.tray_icon = pystray.Icon("BRO_V9", img, "B.R.O. OS V9", menu)
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def snapshot_live(self) -> dict[str, Any]:
        tmr = {"remaining": max(0, int(round(self.active_timer["end"] - time.time()))), "total": self.active_timer["total"]} if self.active_timer else None
        return {
            "state": self.state_key, "status": self.status_text,
            "level": round(self.audio_level, 3), "speaking": self.tts.is_speaking,
            "recording": self.voice.is_recording, "timer": tmr,
        }

    def snapshot_state(self) -> dict[str, Any]:
        timer_info = {"label": self.active_timer["label"], "remaining": max(0, int(round(self.active_timer["end"] - time.time()))), "total": self.active_timer["total"]} if self.active_timer else None
        with self._state_lock:
            msgs, rev = list(self.messages), self._msg_rev
        pkey, pspec = get_active_persona(self.config)
        return {
            "state": self.state_key, "status": self.status_text, "busy": self.busy,
            "speaking": self.tts.is_speaking, "recording": self.voice.is_recording,
            "active_mic": self.voice.active_mic_name, "level": round(self.audio_level, 3),
            "kws_ready": self.voice.kws_active, "vad_ready": self.voice.vad_active,
            "kokoro_ready": self.tts.has_kokoro_ready(),
            "indexed_apps_count": len(self.commands.get_all_apps_map()),
            "heard": self.heard_text, "heard_active": self.heard_active, "heard_reason": self.heard_reason,
            "active_persona": pkey, "persona": pspec,
            "timer": timer_info, "alarms": [a for a in load_alarms() if a.get("ts", 0) > time.time()],
            "telemetry": self.telemetry, "processes": self.top_processes,
            "messages": msgs, "msg_rev": rev, "config": self.config,
            "available_models": self.available_models, "groq_stt_models": GROQ_STT_MODELS,
            "gemini_models": GEMINI_MODEL_POOL, "skill_styles": SKILL_STYLES,
            "kokoro_voices": KOKORO_VOICES, "edge_voices": EDGE_VOICES,
            "mics": self.cached_mics, "memories": load_memories(),
            "presets": PROVIDER_PRESETS, "tool_names": sorted(self.commands.tool_map.keys()),
        }

    def shutdown(self) -> None:
        self.closing = True
        self.orb.stop()
        self.voice.stop()
        self.tts.stop()
        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        os._exit(0)


# ==============================================================================
# MULTI-THREADED LOCAL API + SERVER-SENT EVENTS (SSE) STREAMING SERVER
# ==============================================================================
class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_handler(runtime: BroRuntime):
    hud_path = APP_DIR / "hud.html"

    class BroHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, obj: Any, code: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length", "0") or 0)
            return json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}

        def do_GET(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            if path in {"/", "/index.html"}:
                raw = hud_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if path == "/api/ping":
                self._send_json({"ok": True, "version": 9})
                return
            if path == "/api/state":
                self._send_json(runtime.snapshot_state())
                return
            if path == "/api/events":
                # Server-Sent Events push stream (eliminates 16 HTTP requests/sec!)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                runtime._sse_clients += 1
                last_sent_rev = -1
                last_live_json = ""
                try:
                    while not runtime.closing:
                        cur_rev = runtime._state_rev
                        if cur_rev != last_sent_rev:
                            last_sent_rev = cur_rev
                            payload = json.dumps(runtime.snapshot_state(), ensure_ascii=False)
                            self.wfile.write(f"event: state\ndata: {payload}\n\n".encode("utf-8"))
                            self.wfile.flush()
                        live_j = json.dumps(runtime.snapshot_live(), ensure_ascii=False)
                        if live_j != last_live_json:
                            last_live_json = live_j
                            self.wfile.write(f"event: live\ndata: {live_j}\n\n".encode("utf-8"))
                            self.wfile.flush()
                        time.sleep(0.08)
                except Exception:
                    pass
                finally:
                    runtime._sse_clients = max(0, runtime._sse_clients - 1)
                return
            self._send_json({"error": "Not found"}, 404)

        def do_POST(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            try:
                body = self._read_json()

                if path == "/api/chat":
                    runtime.dispatch_chat(str(body.get("text", "")))
                    self._send_json({"ok": True})
                    return
                if path == "/api/talk":
                    runtime.trigger_talk()
                    self._send_json({"ok": True})
                    return
                if path == "/api/stop_tts":
                    runtime.tts.stop()
                    runtime.voice.ducker.restore()
                    runtime.voice.set_ready_status()
                    self._send_json({"ok": True})
                    return
                if path == "/api/clear":
                    runtime.clear_chat()
                    self._send_json({"ok": True})
                    return
                if path == "/api/listen_mode":
                    runtime.set_listen_mode(str(body.get("mode", "wake")))
                    self._send_json({"ok": True})
                    return
                if path == "/api/skill":
                    runtime.set_skill_style(str(body.get("style", "AUTO")))
                    self._send_json({"ok": True})
                    return
                if path == "/api/persona/switch":
                    runtime.set_persona(str(body.get("persona", "JARVIS")), greet=bool(body.get("greet", False)))
                    self._send_json({"ok": True})
                    return
                if path == "/api/persona/test_voice":
                    pspec = {
                        "tts_mode": str(body.get("tts_mode", "kokoro")),
                        "kokoro_voice": str(body.get("kokoro_voice", "bm_george")),
                        "kokoro_lang": "en-gb" if str(body.get("kokoro_voice", "")).startswith("b") else "en-us",
                        "kokoro_speed": float(body.get("kokoro_speed", 1.0)),
                        "edge_voice": str(body.get("edge_voice", "en-GB-RyanNeural")),
                        "pitch": int(body.get("pitch", 0)),
                        "rate": 5,
                    }
                    txt = str(body.get("text", "Systems online."))
                    runtime.tts.stop()
                    threading.Thread(target=lambda: runtime.tts.speak(txt, persona_override=pspec), daemon=True).start()
                    self._send_json({"ok": True})
                    return
                if path == "/api/persona/update":
                    key = str(body.get("key", "")).upper()
                    personas = runtime.config.get("personas") or DEFAULT_PERSONAS
                    if key in personas:
                        for f in ("display", "wake_words", "tts_mode", "kokoro_voice", "kokoro_speed", "edge_voice", "pitch", "primary", "secondary", "bg", "greeting", "prompt"):
                            if f in body:
                                personas[key][f] = body[f]
                        personas[key]["kokoro_lang"] = "en-gb" if str(personas[key].get("kokoro_voice", "")).startswith("b") else "en-us"
                        runtime.config["personas"] = personas
                        runtime.config["active_persona"] = key
                        save_config(runtime.config)
                        runtime.voice.rebuild_keywords()
                        runtime.notify_state_changed()
                    self._send_json({"ok": True})
                    return
                if path == "/api/tool/run":
                    res = runtime.commands.exec_tool(str(body.get("name", "")), body.get("args") or {})
                    runtime.notify_state_changed()
                    self._send_json({"ok": True, "result": res})
                    return
                if path == "/api/orb/toggle":
                    self._send_json({"ok": True, "visible": runtime.toggle_orb()})
                    return
                if path == "/api/mic/refresh":
                    runtime.voice.restart(refresh_devices=True)
                    time.sleep(0.35)
                    runtime.cached_mics = list_input_mics(False)
                    runtime.notify_state_changed()
                    self._send_json({"ok": True, "mics": runtime.cached_mics, "active_mic": runtime.voice.active_mic_name})
                    return
                if path == "/api/volume":
                    lvl = int(body.get("level", 50))
                    threading.Thread(target=lambda: runtime.commands.tool_set_volume(level=lvl), daemon=True).start()
                    runtime.telemetry["vol"] = lvl
                    runtime.notify_state_changed()
                    self._send_json({"ok": True})
                    return
                if path == "/api/brightness":
                    lvl = int(body.get("level", 75))
                    threading.Thread(target=lambda: runtime.commands.tool_set_brightness(level=lvl), daemon=True).start()
                    runtime.telemetry["bri"] = lvl
                    runtime.notify_state_changed()
                    self._send_json({"ok": True})
                    return
                if path == "/api/timer/cancel":
                    runtime.cancel_timer()
                    self._send_json({"ok": True})
                    return
                if path == "/api/open_hud":
                    runtime.open_hud()
                    self._send_json({"ok": True})
                    return
                if path == "/api/triggers/add":
                    ph, sp = str(body.get("phrase", "")).strip().lower(), str(body.get("spec", "")).strip()
                    if ph and sp:
                        runtime.config["custom_triggers"][ph] = sp
                        save_config(runtime.config)
                        runtime.notify_state_changed()
                    self._send_json({"ok": True})
                    return
                if path == "/api/triggers/delete":
                    runtime.config["custom_triggers"].pop(str(body.get("phrase", "")).lower(), None)
                    save_config(runtime.config)
                    runtime.notify_state_changed()
                    self._send_json({"ok": True})
                    return
                if path == "/api/apps/browse":
                    self._send_json({"path": win32_browse_file()})
                    return
                if path == "/api/apps/reindex":
                    cnt = runtime.commands.index_installed_apps()
                    runtime.notify_state_changed()
                    self._send_json({"ok": True, "count": cnt})
                    return
                if path == "/api/apps/add":
                    n, p = str(body.get("name", "")).strip().lower(), str(body.get("path", "")).strip()
                    if n and p:
                        runtime.config["allowed_apps"][n] = p
                        save_config(runtime.config)
                        runtime.notify_state_changed()
                    self._send_json({"ok": True})
                    return
                if path == "/api/apps/delete":
                    runtime.config["allowed_apps"].pop(str(body.get("name", "")), None)
                    save_config(runtime.config)
                    runtime.notify_state_changed()
                    self._send_json({"ok": True})
                    return
                if path == "/api/apps/open":
                    self._send_json({"ok": True, "result": runtime.commands.tool_open_app(str(body.get("name", "")))})
                    return
                if path == "/api/routines/add":
                    name = str(body.get("name", "")).strip().lower()
                    if name:
                        apps = [a.strip().lower() for a in str(body.get("apps", "")).split(",") if a.strip()]
                        urls = [u.strip() for u in str(body.get("urls", "")).split(",") if u.strip()]
                        vol = int(body["volume"]) if str(body.get("volume", "")).strip().isdigit() else None
                        bri = int(body["brightness"]) if str(body.get("brightness", "")).strip().isdigit() else None
                        tmin = int(body["timer_min"]) if str(body.get("timer_min", "")).strip().isdigit() else 0
                        runtime.config["routines"][name] = {
                            "apps": apps, "urls": urls, "volume": vol, "brightness": bri, "timer_min": tmin,
                            "persona": body.get("persona", "JARVIS"), "skill_style": body.get("skill_style", "AUTO"),
                        }
                        save_config(runtime.config)
                        runtime.notify_state_changed()
                    self._send_json({"ok": True})
                    return
                if path == "/api/routines/delete":
                    runtime.config["routines"].pop(str(body.get("name", "")), None)
                    save_config(runtime.config)
                    runtime.notify_state_changed()
                    self._send_json({"ok": True})
                    return
                if path == "/api/alarms/add":
                    res = runtime.commands.tool_set_alarm(str(body.get("time_24h", "")), str(body.get("label", "Alarm")))
                    runtime.notify_state_changed()
                    self._send_json({"ok": True, "result": res})
                    return
                if path == "/api/alarms/delete":
                    aid = str(body.get("id", ""))
                    save_alarms([a for a in load_alarms() if a.get("id") != aid])
                    runtime.notify_state_changed()
                    self._send_json({"ok": True})
                    return
                if path == "/api/memory/add":
                    res = runtime.commands.tool_remember_fact(str(body.get("fact", "")))
                    runtime.notify_state_changed()
                    self._send_json({"ok": True, "result": res})
                    return
                if path == "/api/memory/delete":
                    idx = int(body.get("index", -1))
                    items = load_memories()
                    if 0 <= idx < len(items):
                        items.pop(idx)
                        save_memories(items)
                        runtime.notify_state_changed()
                    self._send_json({"ok": True})
                    return
                if path == "/api/contacts/add":
                    n, ph = str(body.get("name", "")).strip().lower(), str(body.get("phone", "")).strip()
                    if n:
                        runtime.config["contacts"][n] = ph
                        save_config(runtime.config)
                        runtime.notify_state_changed()
                    self._send_json({"ok": True})
                    return
                if path == "/api/contacts/delete":
                    runtime.config["contacts"].pop(str(body.get("name", "")), None)
                    save_config(runtime.config)
                    runtime.notify_state_changed()
                    self._send_json({"ok": True})
                    return
                if path == "/api/models/fetch":
                    models = fetch_provider_models(
                        str(body.get("provider", "hybrid")), str(body.get("base_url", "")),
                        str(body.get("api_key", "")), runtime.config.get("ollama_host", "http://localhost:11434"),
                    )
                    runtime.available_models = models
                    runtime.notify_state_changed()
                    self._send_json({"models": models})
                    return
                if path == "/api/settings":
                    allowed = {
                        "provider", "base_url", "groq_api_key", "groq_stt_model", "gemini_api_key", "other_api_key",
                        "chat_model", "vision_model", "user_name", "custom_instructions", "memory_turns",
                        "fast_mode", "auto_failover", "ollama_fallback", "mic_gain", "kws_threshold",
                        "mic_device_index", "talk_hotkey", "silence_timeout", "audio_ducking",
                        "bt_hd_audio_guard", "tts_enabled", "ui_opacity", "anim_speed", "anim_density",
                        "orb_size", "ui_font_size", "show_floating_orb", "sound_fx", "startup_greeting",
                    }
                    for k in allowed:
                        if k in body:
                            runtime.config[k] = body[k]
                    save_config(runtime.config)
                    runtime.orb.set_visible(bool(runtime.config.get("show_floating_orb", True)))
                    runtime.voice.rebuild_keywords()
                    runtime._hotkey_restart.set()
                    runtime.notify_state_changed()
                    self._send_json({"ok": True})
                    return
                if path == "/api/shortcut":
                    kind = str(body.get("kind", "desktop"))
                    if kind == "startup":
                        dest = Path(os.environ["APPDATA"]) / r"Microsoft\Windows\Start Menu\Programs\Startup" / "BRO_V9.lnk"
                        msg = "Auto-Start enabled! BRO V9 + Floating Orb will launch silently on Windows boot."
                    else:
                        desktop = Path.home() / "Desktop"
                        if not desktop.exists():
                            desktop = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "OneDrive" / "Desktop"
                        dest = desktop / "BRO_V9.lnk"
                        msg = f"Desktop icon created at {dest}"
                    if getattr(sys, "frozen", False):
                        create_windows_shortcut(dest, sys.executable, "", str(APP_DIR))
                    else:
                        create_windows_shortcut(dest, get_pythonw_executable(), f'"{Path(__file__).resolve()}"', str(APP_DIR))
                    self._send_json({"ok": True, "message": msg})
                    return
                if path == "/api/quit":
                    self._send_json({"ok": True})
                    threading.Timer(0.2, runtime.shutdown).start()
                    return
                self._send_json({"error": "Unknown route"}, 404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 400)

    return BroHandler


# ==============================================================================
# SINGLE-INSTANCE BOOTSTRAPPER
# ==============================================================================
def already_running(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=0.6) as r:
            return r.status == 200
    except Exception:
        return False


def main() -> None:
    port = DEFAULT_PORT
    if already_running(port):
        try:
            urllib.request.urlopen(
                urllib.request.Request(f"http://127.0.0.1:{port}/api/open_hud", data=b"{}", headers={"Content-Type": "application/json"}, method="POST"),
                timeout=1.5,
            )
        except Exception:
            pass
        return

    runtime = BroRuntime(port=port)
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(runtime))
    except OSError:
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(runtime))
        runtime.port = server.server_address[1]

    runtime.start_background_services(enable_voice=True, enable_hotkeys=True, enable_tray=True, enable_orb=True)
    threading.Timer(0.35, lambda: runtime.open_hud()).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        runtime.shutdown()


if __name__ == "__main__":
    main()
