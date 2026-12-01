# ==============================================================================
# B.R.O. OS V9 - 1-CLICK WINDOWS INSTALLER & LAUNCHER
# Right-click -> "Run with PowerShell" (or run .\setup_and_run.ps1 in PowerShell)
# ==============================================================================
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

Write-Host "`n=== B.R.O. OS V9 - CLEAN MODULAR SETUP ===" -ForegroundColor Cyan

# 1. Create clean Python Virtual Environment
if (-not (Test-Path "$Root\.venv\Scripts\python.exe")) {
    Write-Host "[1/4] Creating Python virtual environment (.venv)..." -ForegroundColor Yellow
    python -m venv "$Root\.venv"
}
$Py = "$Root\.venv\Scripts\python.exe"
$PyW = "$Root\.venv\Scripts\pythonw.exe"

# 2. Install all V9 high-performance dependencies
Write-Host "[2/4] Installing V9 packages (sherpa-onnx, kokoro-onnx, rapidfuzz, nvidia-ml-py, etc.)..." -ForegroundColor Yellow
& $Py -m pip install --upgrade pip
& $Py -m pip install sherpa-onnx kokoro-onnx rapidfuzz nvidia-ml-py sounddevice numpy psutil pycaw comtypes screen-brightness-control mss pillow pystray openai edge-tts pygame pyttsx3 faster-whisper

# 3. Auto-Download Local Models (sherpa-onnx 3.3M KWS + Silero VAD + Kokoro 1.0 FP16)
$Models = "$Root\models"
$KwsDir = "$Models\kws"
$KokoroDir = "$Models\kokoro"
New-Item -ItemType Directory -Force -Path $KwsDir, $KokoroDir | Out-Null

Write-Host "[3/4] Downloading local ONNX models (skipped if already present)..." -ForegroundColor Yellow

# 3a. sherpa-onnx Open-Vocabulary Keyword Spotter (gigaspeech 3.3M)
$KwsTar = "$Models\kws_giga.tar.bz2"
if (-not (Get-ChildItem -Path $KwsDir -Filter "tokens.txt" -Recurse -ErrorAction SilentlyContinue)) {
    Write-Host "  -> Downloading sherpa-onnx KWS Zipformer 3.3M (~18 MB)..."
    Invoke-WebRequest -Uri "https://github.com/k2-fsa/sherpa-onnx/releases/download/kws-models/sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01.tar.bz2" -OutFile $KwsTar
    tar -xjf $KwsTar -C $KwsDir
    Remove-Item $KwsTar -Force
}

# 3b. Silero VAD ONNX (~2 MB)
$VadFile = "$Models\silero_vad.onnx"
if (-not (Test-Path $VadFile)) {
    Write-Host "  -> Downloading silero_vad.onnx (~2 MB)..."
    Invoke-WebRequest -Uri "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx" -OutFile $VadFile
}

# 3c. Kokoro-ONNX v1.0 FP16 + voices-v1.0.bin (~192 MB total - 150ms offline Jarvis/Ultron/Vision voice!)
$KokModel = "$KokoroDir\kokoro-v1.0.fp16.onnx"
$KokVoices = "$KokoroDir\voices-v1.0.bin"
if (-not (Test-Path $KokModel)) {
    Write-Host "  -> Downloading kokoro-v1.0.fp16.onnx (~164 MB)..."
    Invoke-WebRequest -Uri "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/kokoro-v1.0.fp16.onnx" -OutFile $KokModel
}
if (-not (Test-Path $KokVoices)) {
    Write-Host "  -> Downloading voices-v1.0.bin (~28 MB)..."
    Invoke-WebRequest -Uri "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/voices-v1.0.bin" -OutFile $KokVoices
}

# 4. Create zero-terminal Desktop Icon & Launch B.R.O. OS V9!
Write-Host "[4/4] Creating Desktop shortcut & launching B.R.O. OS V9..." -ForegroundColor Green
$Desktop = [Environment]::GetFolderPath("Desktop")
$Wsh = New-Object -ComObject WScript.Shell
$Sc = $Wsh.CreateShortcut("$Desktop\BRO_V9.lnk")
$Sc.TargetPath = $PyW
$Sc.Arguments = "`"$Root\main.py`""
$Sc.WorkingDirectory = $Root
$Sc.Description = "B.R.O. OS V9 - 4D Holographic AI"
$Sc.Save()

Start-Process -FilePath $PyW -ArgumentList "`"$Root\main.py`"" -WorkingDirectory $Root
Write-Host "`nDone! B.R.O. OS V9 is now running. Use the BRO_V9 Desktop icon anytime!" -ForegroundColor Cyan
