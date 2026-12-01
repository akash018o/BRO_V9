# B.R.O. OS (V9) — Real-Time Multimodal Desktop AI Agent

A modular, low-latency Windows desktop AI assistant and OS automation platform combining local ONNX speech pipelines, a `<20ms` deterministic fuzzy command router, and automatic cloud/local LLM failover.

## Architecture

- **Tier 1 — Deterministic Local Router (`<20ms`, $0, Offline):** Powered by `RapidFuzz` with compound command splitting (`"open Chrome and set volume to 35"`), fuzzy process termination, and automatic Start Menu + Microsoft Store (UWP) app discovery. Handles 45+ routine OS actions locally without hitting an LLM.
- **Tier 2 — Cloud Reasoning & Vision (Auto-Failover):** Routes open-ended queries, coding help, and highlight-to-ask context to **Groq LPU** (`openai/gpt-oss-20b` / `120b`) with compact dynamic tool schemas, and sends on-demand screen inspection to **Gemini 3 Vision**.
- **Tier 3 — Local Offline Fallback:** Automatically falls back to **Ollama** (`mimo-v2.6:9b` + `qwen3-vl:8b-instruct`) when offline and GPU VRAM is available.

## Key Features

- **Streaming Wake-Word & Neural VAD:** Uses `sherpa-onnx` (Zipformer 3.3M) open-vocabulary keyword spotting for 5 switchable personas (**J.A.R.V.I.S.**, **U.L.T.R.O.N.**, **V.I.S.I.O.N.**, **B.R.O.**, and **Custom**) paired with streaming **Silero VAD** (`0.65s` endpointing).
- **Hybrid Low-Latency Voice Output:** `~150ms` local PCM synthesis via **Kokoro-ONNX** for English personas alongside neural **Edge-TTS** for Indian Hinglish.
- **Audio & Stability Engineering:** Per-app Windows audio ducking (`pycaw`), Bluetooth HD Audio Guard (keeps wireless earbuds in Stereo A2DP), persistent thread-safe COM, and `faulthandler` crash logging.
- **Real-Time Control HUD & Floating Orb:** Server-Sent Events (SSE) web HUD with driver-level GPU telemetry (`pynvml`), live process manager, custom voice macros, and a zero-allocation floating desktop orb with live mini-captions.

## Project Structure

```text
BRO_V9/
├── main.py             # Single-instance daemon, SSE server, hotkeys, tray, floating orb
├── voice.py            # sherpa-onnx KWS, Silero VAD, audio ducking, Groq STT, Kokoro + Edge TTS
├── commands.py         # Tier 1 <20ms RapidFuzz router, compound splitter, 45+ OS tools
├── brain.py            # Tier 2 Groq/Gemini Vision + Tier 3 Ollama auto-failover
├── config.py           # Persona definitions, Win32 helpers, pynvml telemetry
├── hud.html            # 4D kinetic control HUD, Persona Studio, Control Center
└── setup_and_run.ps1   # 1-click Windows venv, pip, ONNX model downloader & shortcut setup
```

## Quick Start (Windows)

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\setup_and_run.ps1
```

Open **Settings & Studio** inside the HUD to add your free **Groq** (`gsk_...`) and **Gemini** (`AQ...`) API keys.

> **Security Note:** Never commit `bro_v9_config.json` or hardcode API keys in `config.py`. All personal configs, memories, and local models are excluded via `.gitignore`.
