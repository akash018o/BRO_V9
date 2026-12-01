B.R.O. OS V9 — QUICKSTART
=========================
1. Extract this folder anywhere (e.g. C:\BRO_V9\).
2. Make sure any older BRO daemon in your Windows System Tray is closed (Right-click -> Quit).
3. Open PowerShell inside the BRO_V9 folder and run:
       Set-ExecutionPolicy -Scope Process Bypass
       .\setup_and_run.ps1
4. Inside the HUD -> Settings & Studio:
   - Paste your free Groq API Key (gsk_... from console.groq.com) for ~0.25s Groq Whisper STT
     and Tier 2 fast reasoning (your Gemini AQ. key is pre-filled for See Screen vision).
   - Click "Save & Apply All Settings".
5. Check the 4 status pills under the Core:
   - KWS ✓  (sherpa-onnx streaming wake word: say Jarvis / Ultron / Vision / Bro)
   - VAD ✓  (Silero neural speech end detection: ~0.65s snappy pause)
   - KOKORO ✓ (150ms offline neural voice for Jarvis, Ultron, Vision)
   - APPS N (auto-indexed Start Menu + Microsoft Store apps)
