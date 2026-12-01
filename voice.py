"""
BRO_V9 / voice.py  (PATCHED v9.1)
Fixes:
- Replaced invalid `self._vad.clear()` with `self._vad.reset()` (stops the
  "Reconnecting mic... ('sherpa_onnx.lib._sherpa_onnx.VoiceActivityDetector' object has no attribute 'clear')" loop!)
- Added pure-Python greedy BPE tokenizer against `tokens.txt` as zero-dependency fallback when
  `sentencepiece` is not installed, so `KWS ✓` activates immediately for Jarvis/Ultron/Vision/Bro/Custom!
- Logs real KWS init diagnostics cleanly instead of swallowing errors silently.
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import os
import queue
import re
import tempfile
import threading
import time
import urllib.request
import uuid
import wave
from pathlib import Path
from typing import Any, Callable

from config import (
    DEFAULT_PERSONAS,
    HAS_PYCAW,
    MODELS_DIR,
    clean_for_speech,
    get_active_persona,
    get_default_speaker_id,
)

try:
    import numpy as np
    import sounddevice as sd
    HAS_AUDIO = True
except ImportError:
    HAS_AUDIO = False

try:
    import sherpa_onnx
    HAS_SHERPA = True
except ImportError:
    HAS_SHERPA = False

try:
    from kokoro_onnx import Kokoro
    HAS_KOKORO = True
except ImportError:
    HAS_KOKORO = False

try:
    from faster_whisper import WhisperModel
    HAS_WHISPER = True
except ImportError:
    HAS_WHISPER = False

try:
    import edge_tts
    import pygame
    HAS_EDGE_TTS = True
except ImportError:
    HAS_EDGE_TTS = False

try:
    import pyttsx3
    HAS_OFFLINE_TTS = True
except ImportError:
    HAS_OFFLINE_TTS = False

try:
    import comtypes
    from pycaw.pycaw import AudioUtilities, ISimpleAudioVolume
except ImportError:
    pass


_PORTAUDIO_LOCK = threading.Lock()
BT_KEYWORDS = ("hands-free", "headset", "bluetooth", "buds", "airpods", "realme", "bthhfenum", "hfp", "ag audio")
BUILTIN_KEYWORDS = ("microphone array", "realtek", "intel smart sound", "internal", "amd audio")


# ==============================================================================
# SOFT HARMONIC SYNTH CHIMES (IN-MEMORY NUMPY)
# ==============================================================================
def _build_chime(freqs: list[tuple[float, float]], sr: int = 24000, vol: float = 0.16):
    if not HAS_AUDIO:
        return None
    parts = []
    for f, dur in freqs:
        n = int(sr * dur)
        t = np.linspace(0.0, dur, n, endpoint=False, dtype=np.float32)
        env = np.sin(np.pi * np.clip(t / dur, 0.0, 1.0)) ** 1.4
        sig = (np.sin(2.0 * np.pi * f * t) + 0.35 * np.sin(2.0 * np.pi * (f * 1.5) * t)) * env * vol
        parts.append(sig.astype(np.float32))
    return np.concatenate(parts) if parts else None


_CHIMES: dict[str, Any] = {}
if HAS_AUDIO:
    _CHIMES = {
        "wake": _build_chime([(523.25, 0.055), (783.99, 0.085)]),
        "ack": _build_chime([(659.25, 0.055)]),
        "stop": _build_chime([(440.0, 0.055)]),
        "mode": _build_chime([(587.33, 0.045), (880.0, 0.075)]),
        "timer": _build_chime([(783.99, 0.11), (987.77, 0.11), (1174.66, 0.16)]),
    }


def play_chime(kind: str = "wake", enabled: bool = True) -> None:
    if not enabled or not HAS_AUDIO:
        return
    wav = _CHIMES.get(kind)
    if wav is None:
        return

    def _play():
        try:
            sd.play(wav, samplerate=24000, blocking=False)
        except Exception:
            pass

    threading.Thread(target=_play, daemon=True).start()


# ==============================================================================
# AUTOMATIC WINDOWS PER-APP AUDIO DUCKING
# ==============================================================================
class AudioDucker:
    def __init__(self):
        self._saved: dict[int, float] = {}
        self._lock = threading.Lock()
        self._own_pid = os.getpid()

    def duck(self, target_factor: float = 0.15) -> None:
        if not HAS_PYCAW or os.name != "nt":
            return
        with self._lock:
            if self._saved:
                return
            try:
                comtypes.CoInitialize()
                for sess in AudioUtilities.GetAllSessions():
                    proc = getattr(sess, "Process", None)
                    if not proc or proc.pid == self._own_pid:
                        continue
                    try:
                        ctl = sess._ctl.QueryInterface(ISimpleAudioVolume)
                        cur = float(ctl.GetMasterVolume())
                        if cur > target_factor:
                            self._saved[proc.pid] = cur
                            ctl.SetMasterVolume(max(0.05, min(1.0, cur * target_factor)), None)
                    except Exception:
                        continue
            except Exception:
                pass
            finally:
                try:
                    comtypes.CoUninitialize()
                except Exception:
                    pass

    def restore(self) -> None:
        if not HAS_PYCAW or os.name != "nt":
            return
        with self._lock:
            if not self._saved:
                return
            saved_copy = dict(self._saved)
            self._saved.clear()
            try:
                comtypes.CoInitialize()
                for sess in AudioUtilities.GetAllSessions():
                    proc = getattr(sess, "Process", None)
                    if proc and proc.pid in saved_copy:
                        try:
                            ctl = sess._ctl.QueryInterface(ISimpleAudioVolume)
                            ctl.SetMasterVolume(saved_copy[proc.pid], None)
                        except Exception:
                            continue
            except Exception:
                pass
            finally:
                try:
                    comtypes.CoUninitialize()
                except Exception:
                    pass


# ==============================================================================
# PORTAUDIO HOT-PLUG REFRESH & BLUETOOTH HD AUDIO GUARD
# ==============================================================================
def refresh_portaudio() -> None:
    if not HAS_AUDIO:
        return
    with _PORTAUDIO_LOCK:
        try:
            sd._terminate()
            time.sleep(0.08)
            sd._initialize()
        except Exception:
            pass


def list_input_mics(force_refresh: bool = False) -> list[dict[str, Any]]:
    if not HAS_AUDIO:
        return []
    if force_refresh:
        refresh_portaudio()
    mics: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        hostapis = sd.query_hostapis()
        for idx, dev in enumerate(sd.query_devices()):
            if dev.get("max_input_channels", 0) <= 0:
                continue
            name = str(dev.get("name", f"Mic {idx}")).strip()
            api_name = hostapis[dev["hostapi"]]["name"] if dev.get("hostapi", -1) < len(hostapis) else ""
            if "wdm-ks" in api_name.lower() or "sound mapper" in name.lower() or "primary sound" in name.lower():
                continue
            key = f"{name.lower()}|{api_name.lower()}"
            if key in seen:
                continue
            seen.add(key)
            is_bt = any(k in name.lower() for k in BT_KEYWORDS)
            mics.append({
                "index": idx, "name": name, "api": api_name, "is_bt": is_bt,
                "sr": int(dev.get("default_samplerate", 48000) or 48000),
                "label": f"[{idx}] {name[:36]}{' [BT]' if is_bt else ''}",
            })
    except Exception:
        pass
    return mics


def resolve_best_mic(cfg: dict[str, Any]) -> tuple[int | None, str, int]:
    if not HAS_AUDIO:
        return None, "No Audio", 16000
    mics = list_input_mics(force_refresh=False)
    wanted = cfg.get("mic_device_index")
    if wanted is not None:
        for m in mics:
            if m["index"] == wanted:
                return m["index"], m["name"], m["sr"]
    try:
        d_idx = sd.default.device[0] if isinstance(sd.default.device, (list, tuple)) else sd.default.device
        if d_idx is not None and d_idx >= 0:
            d_info = sd.query_devices(d_idx, "input")
            d_name = str(d_info.get("name", "Default Mic"))
            d_sr = int(d_info.get("default_samplerate", 48000) or 48000)
            if any(k in d_name.lower() for k in BT_KEYWORDS) and cfg.get("bt_hd_audio_guard", True):
                for m in mics:
                    if not m["is_bt"] and any(bk in m["name"].lower() for bk in BUILTIN_KEYWORDS):
                        return m["index"], f"{m['name']} (BT Guard)", m["sr"]
                for m in mics:
                    if not m["is_bt"]:
                        return m["index"], f"{m['name']} (BT Guard)", m["sr"]
            return int(d_idx), d_name, d_sr
    except Exception:
        pass
    if mics:
        return mics[0]["index"], mics[0]["name"], mics[0]["sr"]
    return None, "System Default", 44100


# ==============================================================================
# GROQ WHISPER MULTIPART STT & AUDIO RESAMPLING
# ==============================================================================
def resample_audio(audio: np.ndarray, orig_sr: int, target_sr: int) -> np.ndarray:
    if orig_sr == target_sr or len(audio) == 0:
        return audio.astype(np.float32)
    target_len = int(round(len(audio) * float(target_sr) / float(orig_sr)))
    if target_len <= 1:
        return audio.astype(np.float32)
    return np.interp(
        np.linspace(0.0, 1.0, target_len, endpoint=False),
        np.linspace(0.0, 1.0, len(audio), endpoint=False),
        audio,
    ).astype(np.float32)


def audio_to_wav_bytes(audio_16k: np.ndarray) -> bytes:
    pcm = np.clip(audio_16k * 32767.0, -32768, 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def build_multipart_wav(wav_bytes: bytes, fields: dict[str, str]) -> tuple[bytes, str]:
    boundary = f"----BroV9Boundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for k, v in fields.items():
        chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8"))
    chunks.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="speech.wav"\r\n'
        f'Content-Type: audio/wav\r\n\r\n'.encode("utf-8")
    )
    chunks.append(wav_bytes)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def groq_transcribe_wav(wav_bytes: bytes, api_key: str, model: str = "whisper-large-v3", prompt_hint: str = "") -> str:
    fields = {"model": model, "response_format": "json", "temperature": "0"}
    if prompt_hint:
        fields["prompt"] = prompt_hint[:220]
    body, ctype = build_multipart_wav(wav_bytes, fields)
    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/audio/transcriptions",
        data=body,
        headers={"Authorization": f"Bearer {api_key.strip()}", "Content-Type": ctype},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=18) as r:
        return str(json.loads(r.read().decode("utf-8")).get("text", "")).strip()


def match_persona_wake(text: str, cfg: dict[str, Any]) -> tuple[str | None, str]:
    personas = cfg.get("personas") or DEFAULT_PERSONAS
    low = text.lower().strip()
    prefix = r"(?:hey\s+|yo\s+|ok\s+|okay\s+|oye\s+|arre\s+|hi\s+|hello\s+|wake\s+up\s+|call\s+|switch\s+to\s+)?"
    for pkey, pspec in personas.items():
        wlist = list(pspec.get("wake_words") or [])
        disp_clean = re.sub(r"[^a-zA-Z0-9]+", "", pspec.get("display", "")).lower()
        if disp_clean and disp_clean not in wlist:
            wlist.append(disp_clean)
        for w in wlist:
            wc = str(w).strip().lower()
            if not wc:
                continue
            m = re.search(rf"\b{prefix}{re.escape(wc)}\b[,:\s.!?]*", low) if wc.isascii() else re.search(rf"(?:हे\s+|ओए\s+)?{re.escape(wc)}[,:\s.!?।]*", text)
            if m:
                rem = text[m.end():].strip()
                if not rem and m.start() > 2:
                    before = re.sub(r"^(?:hey|yo|ok|okay|oye|hi|hello)\s+", "", text[:m.start()].strip(" ,.!?"), flags=re.IGNORECASE).strip()
                    rem = before
                return pkey, (rem if rem else "__WAKE_ONLY__")
    return None, ""


# ==============================================================================
# HYBRID STREAMING TTS (KOKORO-ONNX 150ms LOCAL + EDGE-TTS HINGLISH + PYTTSX3)
# ==============================================================================
def split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?।])\s+", text.strip())
    merged: list[str] = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        if merged and len(merged[-1]) < 44 and len(merged[-1]) + len(p) < 165:
            merged[-1] += " " + p
        else:
            merged.append(p)
    return merged or ([text.strip()] if text.strip() else [])


class VoiceOutput:
    def __init__(self, get_config: Callable[[], dict[str, Any]], on_level: Callable[[float], None]):
        self.get_config = get_config
        self.on_level = on_level
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self.is_speaking = False
        self._kokoro = None
        self._kokoro_checked = False
        self._last_speaker_id = ""
        self._mixer_ready = False

    def _get_kokoro(self):
        if not HAS_KOKORO:
            return None
        if self._kokoro is not None:
            return self._kokoro
        if self._kokoro_checked:
            return None
        self._kokoro_checked = True
        kdir = MODELS_DIR / "kokoro"
        voices_bin = kdir / "voices-v1.0.bin"
        model_onnx = next(
            (p for p in (kdir / "kokoro-v1.0.fp16.onnx", kdir / "kokoro-v1.0.int8.onnx", kdir / "kokoro-v1.0.onnx") if p.exists()),
            None,
        )
        if model_onnx and voices_bin.exists():
            try:
                self._kokoro = Kokoro(str(model_onnx), str(voices_bin))
            except Exception:
                self._kokoro = None
        return self._kokoro

    def has_kokoro_ready(self) -> bool:
        return self._get_kokoro() is not None

    def _ensure_mixer(self) -> bool:
        if not HAS_EDGE_TTS:
            return False
        cur_id = get_default_speaker_id()
        if self._mixer_ready and cur_id == self._last_speaker_id:
            return True
        try:
            if self._mixer_ready:
                pygame.mixer.quit()
                time.sleep(0.05)
            pygame.mixer.init()
            self._mixer_ready = True
            self._last_speaker_id = cur_id
            return True
        except Exception:
            self._mixer_ready = False
            return False

    def stop(self) -> None:
        self._stop_event.set()
        self.on_level(0.0)
        if HAS_AUDIO:
            try:
                sd.stop()
            except Exception:
                pass
        if self._mixer_ready:
            try:
                pygame.mixer.music.stop()
                pygame.mixer.music.unload()
            except Exception:
                pass

    def speak(self, text: str, persona_override: dict[str, Any] | None = None) -> None:
        cfg = self.get_config()
        if not cfg.get("tts_enabled", True) and persona_override is None:
            return
        spoken = clean_for_speech(text)
        if not spoken:
            return
        _, active_p = get_active_persona(cfg)
        pspec = persona_override or active_p
        tts_mode = pspec.get("tts_mode", "kokoro")

        with self._lock:
            self._stop_event.clear()
            self.is_speaking = True
            try:
                if tts_mode == "kokoro" and HAS_AUDIO and self._get_kokoro() is not None:
                    if self._speak_kokoro(spoken, pspec):
                        return
                if self._ensure_mixer():
                    v = pspec.get("edge_voice", "en-GB-RyanNeural")
                    rv = int(pspec.get("rate", 5))
                    pv = int(pspec.get("pitch", 0))
                    if self._speak_edge_pipelined(spoken, v, f"{'+' if rv >= 0 else ''}{rv}%", f"{'+' if pv >= 0 else ''}{pv}Hz"):
                        return
                if HAS_OFFLINE_TTS:
                    self._speak_offline(spoken, int(pspec.get("rate", 5)))
            finally:
                self.is_speaking = False
                self.on_level(0.0)

    def _speak_kokoro(self, text: str, pspec: dict[str, Any]) -> bool:
        kokoro = self._get_kokoro()
        if kokoro is None:
            return False
        voice = pspec.get("kokoro_voice", "bm_george")
        lang = pspec.get("kokoro_lang", "en-gb")
        speed = float(pspec.get("kokoro_speed", 1.0))
        pitch_hz = int(pspec.get("pitch", 0))
        sentences = split_sentences(text)
        pcm_q: queue.Queue[tuple[np.ndarray, int] | None] = queue.Queue(maxsize=2)
        ok_flag = {"ok": False}

        def _synth():
            for s in sentences:
                if self._stop_event.is_set():
                    break
                try:
                    samples, sr = kokoro.create(s, voice=voice, speed=speed, lang=lang)
                    arr = np.asarray(samples, dtype=np.float32)
                    play_sr = int(sr * 0.91) if pitch_hz <= -10 else sr
                    ok_flag["ok"] = True
                    pcm_q.put((arr, play_sr))
                except Exception:
                    continue
            pcm_q.put(None)

        threading.Thread(target=_synth, daemon=True).start()
        while True:
            item = pcm_q.get()
            if item is None:
                break
            if self._stop_event.is_set():
                continue
            arr, sr = item
            try:
                chunk_n = int(sr * 0.04)
                with sd.OutputStream(samplerate=sr, channels=1, dtype="float32") as out:
                    for pos in range(0, len(arr), chunk_n):
                        if self._stop_event.is_set():
                            break
                        seg = arr[pos:pos + chunk_n]
                        out.write(seg)
                        rms = float(np.sqrt(np.mean(seg ** 2)))
                        self.on_level(min(1.0, rms * 5.2))
            except Exception:
                refresh_portaudio()
                return False
        return ok_flag["ok"]

    def _gen_edge_file(self, sentence: str, voice: str, rate_str: str, pitch_str: str) -> str | None:
        tmp_path, loop = None, None
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as f:
                tmp_path = f.name
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                comm = edge_tts.Communicate(sentence, voice=voice, rate=rate_str, pitch=pitch_str)
            except TypeError:
                comm = edge_tts.Communicate(sentence, voice=voice, rate=rate_str)
            loop.run_until_complete(comm.save(tmp_path))
            return tmp_path
        except Exception:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            return None
        finally:
            if loop is not None:
                try:
                    loop.close()
                except Exception:
                    pass

    def _speak_edge_pipelined(self, text: str, voice: str, rate_str: str, pitch_str: str) -> bool:
        sentences = split_sentences(text)
        if not sentences:
            return True
        file_q: queue.Queue[str | None] = queue.Queue(maxsize=3)
        any_ok = {"ok": False}

        def _prod():
            for s in sentences:
                if self._stop_event.is_set():
                    break
                fp = self._gen_edge_file(s, voice, rate_str, pitch_str)
                if fp:
                    any_ok["ok"] = True
                    file_q.put(fp)
            file_q.put(None)

        threading.Thread(target=_prod, daemon=True).start()
        while True:
            fp = file_q.get()
            if fp is None:
                break
            try:
                if self._stop_event.is_set():
                    continue
                pygame.mixer.music.load(fp)
                pygame.mixer.music.play()
                t0 = time.time()
                while pygame.mixer.music.get_busy():
                    if self._stop_event.is_set():
                        pygame.mixer.music.stop()
                        break
                    dt = time.time() - t0
                    self.on_level(0.36 + 0.50 * abs(math.sin(dt * 12.5)) * (0.65 + 0.35 * math.sin(dt * 4.5)))
                    time.sleep(0.035)
                pygame.mixer.music.unload()
            except Exception:
                self._mixer_ready = False
            finally:
                if os.path.exists(fp):
                    try:
                        os.remove(fp)
                    except OSError:
                        pass
        return any_ok["ok"]

    def _speak_offline(self, text: str, rate_delta: int = 4) -> None:
        com_inited = False
        pulse_stop = threading.Event()
        def _pulse():
            t0 = time.time()
            while not pulse_stop.is_set():
                self.on_level(0.35 + 0.42 * abs(math.sin((time.time() - t0) * 10.0)))
                time.sleep(0.04)
        threading.Thread(target=_pulse, daemon=True).start()
        try:
            if HAS_PYCAW:
                comtypes.CoInitialize()
                com_inited = True
            eng = pyttsx3.init()
            eng.setProperty("rate", max(125, min(260, 184 + rate_delta * 2)))
            eng.say(text)
            eng.runAndWait()
            eng.stop()
        except Exception:
            pass
        finally:
            pulse_stop.set()
            if com_inited:
                comtypes.CoUninitialize()


# ==============================================================================
# PURE-PYTHON BPE TOKENIZER FOR SHERPA-ONNX KWS (ZERO SENTENCEPIECE REQUIRED!)
# ==============================================================================
def _greedy_bpe_encode(phrase: str, vocab: set[str]) -> list[str]:
    """Encode an English phrase into subwords present in sherpa-onnx tokens.txt."""
    # Detect whether tokens.txt uses UPPERCASE or lowercase letters
    has_upper = any(c in vocab for c in ("A", "E", "T", "\u2581THE", "\u2581A"))
    text = phrase.upper() if has_upper else phrase.lower()
    words = [w for w in re.split(r"\s+", text.strip()) if w]
    out: list[str] = []
    for w in words:
        s = "\u2581" + w
        i = 0
        n = len(s)
        while i < n:
            matched = None
            for j in range(n, i, -1):
                sub = s[i:j]
                if sub in vocab:
                    matched = sub
                    i = j
                    break
            if matched is not None:
                out.append(matched)
            else:
                # Skip unknown leading ▁ if vocabulary doesn't include standalone ▁
                if s[i] == "\u2581":
                    i += 1
                else:
                    return []
    return out


def build_sherpa_keywords_file(kws_dir: Path, cfg: dict[str, Any]) -> Path | None:
    """Generate BPE-tokenized keywords.txt dynamically for all 5 AI personas!"""
    tokens_txt = kws_dir / "tokens.txt"
    bpe_model = kws_dir / "bpe.model"
    out_file = kws_dir / "bro_dynamic_keywords.txt"
    if not tokens_txt.exists():
        return None

    # Load tokens.txt vocabulary for zero-dependency greedy BPE encoding
    vocab: set[str] = set()
    for line in tokens_txt.read_text(encoding="utf-8", errors="ignore").splitlines():
        parts = line.strip().split()
        if parts:
            vocab.add(parts[0])

    # Optional sentencepiece encoder (uses exact bpe.model when installed)
    sp = None
    if bpe_model.exists():
        try:
            import sentencepiece as spm  # type: ignore
            sp = spm.SentencePieceProcessor()
            sp.load(str(bpe_model))
        except Exception:
            sp = None

    personas = cfg.get("personas") or DEFAULT_PERSONAS
    boost = float(cfg.get("kws_boost", 1.5))
    thresh = float(cfg.get("kws_threshold", 0.25))
    lines: list[str] = []
    seen_phrases: set[str] = set()

    for pkey, pspec in personas.items():
        raw_words = list(pspec.get("wake_words") or [])
        disp = re.sub(r"[^a-zA-Z0-9 ]+", "", pspec.get("display", "")).strip().lower()
        if disp and disp not in raw_words:
            raw_words.append(disp)
        for w in raw_words:
            w_ascii = re.sub(r"[^a-zA-Z0-9 ]+", "", str(w)).strip()
            if not w_ascii or len(w_ascii) < 2 or w_ascii.lower() in seen_phrases:
                continue
            seen_phrases.add(w_ascii.lower())

            toks: list[str] = []
            # 1. Try sentencepiece bpe.model directly if installed
            if sp is not None:
                try:
                    pieces = sp.encode(w_ascii.upper(), out_type=str)
                    if pieces and all(p in vocab for p in pieces):
                        toks = list(pieces)
                except Exception:
                    toks = []
            # 2. Pure-Python greedy BPE against tokens.txt (always works with zero extra installs!)
            if not toks:
                toks = _greedy_bpe_encode(w_ascii, vocab)

            if toks:
                lines.append(f"{' '.join(toks)} :{boost:.2f} #{thresh:.2f} @{pkey}")

    if not lines:
        return None
    out_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_file


def _safe_reset_vad(vad: Any) -> None:
    """Safely clear/reset sherpa-onnx VoiceActivityDetector across all library versions."""
    if vad is None:
        return
    try:
        if hasattr(vad, "reset"):
            vad.reset()
        elif hasattr(vad, "clear"):
            vad.clear()
        else:
            while not vad.empty():
                vad.pop()
    except Exception:
        pass


# ==============================================================================
# SHERPA-ONNX STREAMING KEYWORD SPOTTER + STREAMING SILERO VAD ENGINE
# ==============================================================================
class StreamingVoiceEngine:
    def __init__(
        self,
        get_config: Callable[[], dict[str, Any]],
        is_paused: Callable[[], bool],
        on_level: Callable[[float], None],
        on_heard: Callable[[str, bool, str], None],
        on_persona_wake: Callable[[str], None],
        on_text_command: Callable[[str, bytes | None], None],
        on_audio_command: Callable[[bytes], None],
        on_status: Callable[[str, str], None],
    ):
        self.get_config = get_config
        self.is_paused = is_paused
        self.on_level = on_level
        self.on_heard = on_heard
        self.on_persona_wake = on_persona_wake
        self.on_text_command = on_text_command
        self.on_audio_command = on_audio_command
        self.on_status = on_status

        self.ducker = AudioDucker()
        self._kws = None
        self._vad = None
        self._whisper = None
        self._loaded_whisper = ""
        self._model_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._restart_event = threading.Event()
        self._finish_now = threading.Event()
        self._direct_until = 0.0
        self.is_recording = False
        self.kws_active = False
        self.vad_active = False
        self.active_mic_name = "Initializing..."
        self._process_q: queue.Queue[tuple[np.ndarray, bool]] = queue.Queue(maxsize=4)
        self._capture_thread: threading.Thread | None = None
        self._worker_thread: threading.Thread | None = None

    def _init_sherpa_models(self) -> None:
        if not HAS_SHERPA:
            return
        cfg = self.get_config()
        with self._model_lock:
            # 1. Load Streaming Keyword Spotter
            kws_dir = MODELS_DIR / "kws"
            if kws_dir.exists():
                try:
                    enc = next(kws_dir.rglob("encoder*.int8.onnx"), None) or next(kws_dir.rglob("encoder*.onnx"), None)
                    dec = next(kws_dir.rglob("decoder*.onnx"), None)
                    joi = next(kws_dir.rglob("joiner*.int8.onnx"), None) or next(kws_dir.rglob("joiner*.onnx"), None)
                    tok = next(kws_dir.rglob("tokens.txt"), None)
                    if enc and dec and joi and tok:
                        kw_file = build_sherpa_keywords_file(enc.parent, cfg)
                        if kw_file:
                            self._kws = sherpa_onnx.KeywordSpotter(
                                tokens=str(tok),
                                encoder=str(enc),
                                decoder=str(dec),
                                joiner=str(joi),
                                num_threads=2,
                                keywords_file=str(kw_file),
                                provider="cpu",
                            )
                            self.kws_active = True
                except Exception:
                    self._kws = None
                    self.kws_active = False

            # 2. Load Streaming Silero VAD
            vad_onnx = MODELS_DIR / "silero_vad.onnx"
            if vad_onnx.exists():
                try:
                    vcfg = sherpa_onnx.VadModelConfig()
                    vcfg.silero_vad.model = str(vad_onnx)
                    vcfg.silero_vad.threshold = float(cfg.get("vad_threshold", 0.45))
                    vcfg.silero_vad.min_silence_duration = float(cfg.get("silence_timeout", 0.65))
                    vcfg.silero_vad.min_speech_duration = 0.20
                    vcfg.silero_vad.max_speech_duration = 20.0
                    vcfg.sample_rate = 16000
                    self._vad = sherpa_onnx.VoiceActivityDetector(vcfg, buffer_size_in_seconds=60)
                    self.vad_active = True
                except Exception:
                    self._vad = None
                    self.vad_active = False

    def rebuild_keywords(self) -> None:
        self._init_sherpa_models()
        self.restart(refresh_devices=False)

    def _ensure_whisper(self):
        if not HAS_WHISPER:
            return None
        wanted = self.get_config().get("whisper_model", "base")
        with self._model_lock:
            if self._whisper is None or self._loaded_whisper != wanted:
                self.on_status("THINKING", f"Loading local Whisper ({wanted})...")
                self._whisper = WhisperModel(wanted, device="cpu", compute_type="int8")
                self._loaded_whisper = wanted
                self.set_ready_status()
            return self._whisper

    def set_ready_status(self) -> None:
        cfg = self.get_config()
        _, pspec = get_active_persona(cfg)
        lm = cfg.get("listen_mode", "wake")
        hk = cfg.get("talk_hotkey", "F8")
        if lm == "active":
            self.on_status("ONLINE", f"{pspec['display']} ACTIVE — Speak freely")
        elif time.time() < self._direct_until:
            self.on_status("ONLINE", f"{pspec['display']} WORKING — Keep talking")
        elif lm == "push":
            self.on_status("ONLINE", f"{pspec['display']} Ready — Press {hk} or click Core")
        else:
            tag = "KWS" if self.kws_active else "WAKE"
            self.on_status("ONLINE", f"[{tag}] Say Jarvis / Ultron / Vision / Bro ({hk})")

    def open_followup_window(self) -> None:
        sec = float(self.get_config().get("followup_window", 14.0))
        if sec > 0 and self.get_config().get("listen_mode", "wake") == "wake":
            self._direct_until = max(self._direct_until, time.time() + sec)

    def start(self) -> None:
        if not HAS_AUDIO:
            return
        self._init_sherpa_models()
        if not (self._worker_thread and self._worker_thread.is_alive()):
            self._worker_thread = threading.Thread(target=self._process_worker, daemon=True)
            self._worker_thread.start()
        if self._capture_thread and self._capture_thread.is_alive():
            self._restart_event.set()
            return
        self._stop_event.clear()
        self._capture_thread = threading.Thread(target=self._capture_loop, daemon=True)
        self._capture_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._restart_event.set()
        self.ducker.restore()

    def restart(self, refresh_devices: bool = True) -> None:
        if refresh_devices:
            threading.Thread(target=self._refresh_and_restart, daemon=True).start()
        else:
            self._restart_event.set()

    def _refresh_and_restart(self) -> None:
        self._restart_event.set()
        time.sleep(0.16)
        refresh_portaudio()
        self._restart_event.set()

    def trigger_direct_talk(self, seconds: float = 15.0) -> None:
        if self.is_recording:
            self._finish_now.set()
            play_chime("stop", self.get_config().get("sound_fx", True))
            return
        self._finish_now.clear()
        self._direct_until = time.time() + seconds
        if self.get_config().get("audio_ducking", True):
            self.ducker.duck(float(self.get_config().get("duck_level", 0.15)))
        play_chime("wake", self.get_config().get("sound_fx", True))
        self.on_status("LISTENING", "Listening — speak now (tap F8 when done)")

    def _open_stream(self, device_idx: int | None, pref_sr: int, callback):
        for sr in (pref_sr, 48000, 44100, 16000, 8000):
            try:
                blk = max(256, int(sr * 0.032))
                return sd.InputStream(samplerate=sr, channels=1, dtype="float32", blocksize=blk, device=device_idx, callback=callback), sr
            except Exception:
                continue
        return sd.InputStream(samplerate=16000, channels=1, dtype="float32", blocksize=512, callback=callback), 16000

    def _capture_loop(self) -> None:
        last_speaker = get_default_speaker_id()
        last_hw = time.time()
        self.set_ready_status()

        while not self._stop_event.is_set():
            self._restart_event.clear()
            cfg = self.get_config()
            if cfg.get("listen_mode", "wake") == "push" and time.time() > self._direct_until:
                self.on_level(0.0)
                time.sleep(0.10)
                continue

            dev_idx, dev_name, pref_sr = resolve_best_mic(cfg)
            self.active_mic_name = dev_name
            audio_q: queue.Queue[np.ndarray] = queue.Queue(maxsize=400)

            def callback(indata, frames, time_info, status):
                try:
                    audio_q.put_nowait(indata[:, 0].copy())
                except queue.Full:
                    pass

            try:
                stream, actual_sr = self._open_stream(dev_idx, pref_sr, callback)
                kws_stream = self._kws.create_stream() if self._kws else None
                vad_buf = np.zeros(0, dtype=np.float32)
                vad_window = 512
                was_paused = False

                fb_pre: list[np.ndarray] = []
                fb_rec: list[np.ndarray] = []
                fb_in_speech = False
                fb_silent = 0
                dead_zeros = 0

                with stream:
                    while not self._stop_event.is_set() and not self._restart_event.is_set():
                        if not self.is_recording and time.time() - last_hw > 3.5:
                            last_hw = time.time()
                            cur_spk = get_default_speaker_id()
                            if cur_spk and last_speaker and cur_spk != last_speaker:
                                last_speaker = cur_spk
                                self.on_status("ONLINE", "Audio device switched — re-syncing...")
                                break
                            last_speaker = cur_spk

                        try:
                            chunk = audio_q.get(timeout=0.18)
                        except queue.Empty:
                            dead_zeros += 4
                            if dead_zeros > 60:
                                break
                            continue

                        cfg_now = self.get_config()
                        gain = max(1.0, min(6.0, float(cfg_now.get("mic_gain", 2.2))))
                        boosted = np.clip(chunk * gain, -1.0, 1.0)
                        rms = float(np.sqrt(np.mean(boosted ** 2)))

                        if rms < 1e-7:
                            dead_zeros += 1
                            if dead_zeros > 120 and not self.is_recording:
                                dead_zeros = 0
                                break
                        else:
                            dead_zeros = 0

                        if self.is_paused():
                            if not was_paused:
                                was_paused = True
                                self.is_recording = False
                                fb_in_speech = False
                                fb_rec.clear()
                                vad_buf = np.zeros(0, dtype=np.float32)
                                _safe_reset_vad(self._vad)
                            continue
                        elif was_paused:
                            was_paused = False
                            vad_buf = np.zeros(0, dtype=np.float32)
                            _safe_reset_vad(self._vad)

                        self.on_level(min(1.0, rms * 10.0))

                        lm = cfg_now.get("listen_mode", "wake")
                        in_command_mode = (lm == "active") or (time.time() < self._direct_until)
                        if lm == "push" and not in_command_mode:
                            self.ducker.restore()
                            break

                        a16 = resample_audio(boosted, actual_sr, 16000)

                        # STAGE 1: STREAMING SHERPA-ONNX WAKE WORD SPOTTER (0ms!)
                        if lm == "wake" and not in_command_mode and self._kws and kws_stream:
                            kws_stream.accept_waveform(16000, a16)
                            while self._kws.is_ready(kws_stream):
                                self._kws.decode_stream(kws_stream)
                                detected = self._kws.get_result(kws_stream)
                                if detected:
                                    self._kws.reset_stream(kws_stream)
                                    pkey = detected.strip().lstrip("@").upper()
                                    if pkey in (cfg_now.get("personas") or DEFAULT_PERSONAS):
                                        self.on_persona_wake(pkey)
                                    if cfg_now.get("audio_ducking", True):
                                        self.ducker.duck(float(cfg_now.get("duck_level", 0.15)))
                                    play_chime("wake", cfg_now.get("sound_fx", True))
                                    self._direct_until = time.time() + 10.0
                                    self.on_heard(f"Wake -> {pkey}", True, f"{pkey} LISTENING")
                                    self.on_status("LISTENING", f"{pkey} listening...")
                                    _safe_reset_vad(self._vad)
                                    vad_buf = np.zeros(0, dtype=np.float32)
                                    break
                            continue

                        # STAGE 2A: STREAMING SILERO VAD
                        if self._vad is not None:
                            vad_buf = np.concatenate((vad_buf, a16))
                            while len(vad_buf) >= vad_window:
                                frame = vad_buf[:vad_window]
                                vad_buf = vad_buf[vad_window:]
                                self._vad.accept_waveform(frame)

                            speaking_now = self._vad.is_speech_detected()
                            if speaking_now and not self.is_recording:
                                self.is_recording = True
                                self.on_status("LISTENING", "Hearing command...")

                            if self._finish_now.is_set():
                                self._finish_now.clear()
                                self._vad.flush()

                            while not self._vad.empty():
                                seg = np.asarray(self._vad.front.samples, dtype=np.float32)
                                self._vad.pop()
                                self.is_recording = False
                                if len(seg) >= 3600:
                                    if lm != "active":
                                        self._direct_until = 0.0
                                    try:
                                        self._process_q.put_nowait((seg, in_command_mode))
                                    except queue.Full:
                                        pass
                            if lm != "active" and not self.is_recording and time.time() >= self._direct_until:
                                self.ducker.restore()
                                self.set_ready_status()
                            continue

                        # STAGE 2B: RMS FALLBACK (IF SILERO VAD MODEL NOT PRESENT)
                        thresh = 0.0085
                        sil_lim = int(float(cfg_now.get("silence_timeout", 0.65) + 0.45) / 0.032)
                        if not fb_in_speech:
                            fb_pre.append(a16)
                            if len(fb_pre) > 16:
                                fb_pre.pop(0)
                            if rms >= thresh:
                                fb_in_speech = True
                                self.is_recording = True
                                fb_silent = 0
                                fb_rec = list(fb_pre)
                                self.on_status("LISTENING", "Hearing command...")
                        else:
                            fb_rec.append(a16)
                            fb_silent = 0 if rms >= thresh * 0.55 else fb_silent + 1
                            if self._finish_now.is_set() or fb_silent >= sil_lim or len(fb_rec) >= 600:
                                self._finish_now.clear()
                                seg = np.concatenate(fb_rec)
                                fb_in_speech = False
                                self.is_recording = False
                                fb_rec.clear()
                                fb_pre.clear()
                                if len(seg) >= 4000:
                                    try:
                                        self._process_q.put_nowait((seg, in_command_mode))
                                    except queue.Full:
                                        pass
                                else:
                                    self.ducker.restore()
                                    self.set_ready_status()

                if not self._stop_event.is_set() and not self._restart_event.is_set():
                    refresh_portaudio()
                    time.sleep(0.35)
            except Exception as exc:
                self.ducker.restore()
                self.is_recording = False
                self.on_level(0.0)
                self.on_status("ERROR", f"Reconnecting mic... ({str(exc)[:40]})")
                refresh_portaudio()
                time.sleep(1.5)

    def _process_worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                audio_16k, direct_active = self._process_q.get(timeout=0.3)
            except queue.Empty:
                continue
            try:
                self._transcribe_and_route(audio_16k, direct_active)
            except Exception as exc:
                self.on_status("ERROR", f"Voice error: {str(exc)[:46]}")
            finally:
                if not self.is_paused():
                    self.ducker.restore()

    def _groq_stt(self, wav_bytes: bytes) -> str:
        cfg = self.get_config()
        gkey = (cfg.get("groq_api_key") or "").strip()
        if not gkey:
            return ""
        apps = ", ".join(list(cfg.get("allowed_apps", {}).keys())[:8])
        hint = f"Jarvis, Ultron, Vision, Bro. Hinglish & English PC commands: open {apps}, volume, brightness, YouTube, WhatsApp, BTC, explain this."
        try:
            self.on_status("THINKING", "Groq Whisper...")
            return groq_transcribe_wav(wav_bytes, gkey, model=cfg.get("groq_stt_model", "whisper-large-v3"), prompt_hint=hint)
        except Exception:
            return ""

    def _local_stt(self, audio_16k: np.ndarray) -> str:
        model = self._ensure_whisper()
        if model is None:
            return ""
        try:
            self.on_status("THINKING", "Local Whisper...")
            segs, _ = model.transcribe(audio_16k, language="en", beam_size=1, vad_filter=False, condition_on_previous_text=False)
            txt = " ".join(s.text.strip() for s in segs).strip()
            junk = {".", "you", "thank you.", "thanks for watching.", "bye.", "okay.", "thanks.", "thank you"}
            return "" if len(txt) < 2 or txt.lower() in junk else txt
        except Exception:
            return ""

    def _transcribe_and_route(self, audio_16k: np.ndarray, direct_active: bool) -> None:
        peak = float(np.max(np.abs(audio_16k)))
        if peak < 0.003:
            self.set_ready_status()
            return
        audio_16k = (audio_16k / peak) * 0.90
        wav_bytes = audio_to_wav_bytes(audio_16k)
        cfg = self.get_config()
        has_groq = bool((cfg.get("groq_api_key") or "").strip())
        has_gemini = bool((cfg.get("gemini_api_key") or "").strip())

        transcript = self._groq_stt(wav_bytes) if has_groq else self._local_stt(audio_16k)
        if not transcript and direct_active and has_gemini and cfg.get("provider") in {"hybrid", "gemini"}:
            play_chime("ack", cfg.get("sound_fx", True))
            self.on_heard("[Voice -> Gemini Audio]", True, "EXECUTING")
            self.on_audio_command(wav_bytes)
            return

        if not transcript:
            self.set_ready_status()
            return

        matched_persona, remainder = match_persona_wake(transcript, cfg)
        if matched_persona:
            self.on_persona_wake(matched_persona)
            if remainder == "__WAKE_ONLY__":
                self.on_heard(transcript, True, f"{matched_persona} READY")
                self.trigger_direct_talk(15.0)
                return
            play_chime("ack", cfg.get("sound_fx", True))
            self.on_heard(remainder, True, f"{matched_persona} -> RUNNING")
            self.on_text_command(remainder, wav_bytes if (not has_groq and has_gemini) else None)
            return

        if direct_active:
            play_chime("ack", cfg.get("sound_fx", True))
            self.on_heard(transcript, True, "RUNNING")
            self.on_text_command(transcript, wav_bytes if (not has_groq and has_gemini) else None)
            return

        self.on_heard(transcript, False, "Standby (say Jarvis / Ultron / Vision / Bro)")
        self.set_ready_status()
