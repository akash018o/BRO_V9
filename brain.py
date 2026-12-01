"""
BRO_V9 / brain.py
Tier 2 Cloud Brain (Groq LPU + Gemini 3 Vision) & Tier 3 Local Ollama Offline Backup.
- Lean 14-tool schema for Tier 2 (Tier 1 handles 30+ routine OS actions locally in <20ms!)
- Strict Gemini 3 thoughtSignature preservation + Atomic History Sanitizer + Multi-Model Failover
- Automatic Groq tool_use_failed self-healing + Smart VRAM Guard before spinning up local Ollama
"""

from __future__ import annotations

import base64
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from config import (
    DEFAULT_PERSONAS,
    GEMINI_MODEL_POOL,
    GROQ_MODEL_POOL,
    PROVIDER_PRESETS,
    SKILL_STYLES,
    get_active_persona,
    is_gpu_heavy_or_fullscreen,
    load_memories,
    read_gpu_metrics,
    strip_thinking,
)

try:
    from openai import OpenAI
    HAS_OPENAI = True
except ImportError:
    HAS_OPENAI = False

try:
    import mss
    from PIL import Image
    HAS_VISION = True
except ImportError:
    HAS_VISION = False


def build_system_prompt(cfg: dict[str, Any]) -> str:
    _, pspec = get_active_persona(cfg)
    skill = cfg.get("skill_style", "AUTO")
    user_name = (cfg.get("user_name") or "Boss").strip()
    extra = (cfg.get("custom_instructions") or "").strip()
    mems = load_memories()
    mem_block = f" User facts: [{'; '.join(m['fact'] for m in mems[-8:])}]." if mems else ""
    skill_block = f" Active skill focus: {SKILL_STYLES[skill]}" if skill != "AUTO" and skill in SKILL_STYLES else ""
    rule = (
        " Use your tools whenever asked to perform PC actions, search web/crypto/weather, inspect the screen, "
        "manage notes/memory/files, or send WhatsApp. Never invent live stats. Keep replies concise."
    )
    parts = [pspec.get("prompt", ""), skill_block, f"Call user '{user_name}' naturally.", mem_block, rule]
    if extra:
        parts.append(f"Rule: {extra}")
    return " ".join(p for p in parts if p)


def fetch_provider_models(provider: str, base_url: str, api_key: str, ollama_host: str) -> list[str]:
    if provider == "ollama":
        with urllib.request.urlopen(urllib.request.Request(f"{ollama_host.rstrip('/')}/api/tags"), timeout=8) as r:
            return sorted(m["name"] for m in json.loads(r.read().decode("utf-8")).get("models", []) if m.get("name"))

    if provider == "gemini":
        if not api_key:
            raise ValueError("Paste your Gemini AQ. key first.")
        req = urllib.request.Request(
            "https://generativelanguage.googleapis.com/v1beta/models?pageSize=100",
            headers={"x-goog-api-key": api_key}, method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=12) as r:
                data = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Gemini HTTP {e.code}: {e.read().decode('utf-8', errors='ignore')[:260]}") from e
        models: list[str] = []
        skip = ("embedding", "imagen", "veo", "aqa", "tts", "robotics", "learnlm", "image-generation", "computer-use", "live", "nano-banana", "gemini-2.0", "gemini-2.5", "gemini-1.")
        for m in data.get("models", []):
            name = (m.get("name") or "").replace("models/", "")
            if "generateContent" in m.get("supportedGenerationMethods", []) and "gemini" in name.lower() and not any(s in name.lower() for s in skip):
                models.append(name)
        models.sort(key=lambda x: (0 if "3.5-flash-lite" in x else 1 if "3.8-flash" in x else 2 if "3.6-flash" in x else 3, x))
        return models or list(GEMINI_MODEL_POOL)

    if not api_key:
        raise ValueError(f"Paste your {provider.upper()} API key first.")
    tbase = "https://api.groq.com/openai/v1" if provider in {"hybrid", "groq"} else base_url.rstrip("/")
    req = urllib.request.Request(f"{tbase}/models", headers={"Authorization": f"Bearer {api_key}"}, method="GET")
    with urllib.request.urlopen(req, timeout=12) as r:
        raw = [m["id"] for m in json.loads(r.read().decode("utf-8")).get("data", []) if m.get("id")]
    if provider in {"hybrid", "groq"}:
        skip = ("whisper", "orpheus", "guard", "safeguard", "tts")
        chat = [m for m in raw if not any(s in m.lower() for s in skip)]
        chat.sort(key=lambda x: (0 if "gpt-oss-20b" in x else 1 if "gpt-oss-120b" in x else 2 if "qwen3.8" in x else 3, x))
        return chat or list(GROQ_MODEL_POOL)
    return sorted(raw)[:80]


def _is_fn_response_turn(turn: dict[str, Any]) -> bool:
    return turn.get("role") == "user" and any(isinstance(p, dict) and "functionResponse" in p for p in (turn.get("parts") or []))


def _is_fn_call_turn(turn: dict[str, Any]) -> bool:
    return turn.get("role") == "model" and any(isinstance(p, dict) and "functionCall" in p for p in (turn.get("parts") or []))


def sanitize_gemini_history(history: list[dict[str, Any]], max_groups: int = 6, strip_tools: bool = False) -> list[dict[str, Any]]:
    groups: list[list[dict[str, Any]]] = []
    i, n = 0, len(history)
    while i < n:
        turn = history[i]
        if turn.get("role") != "user" or _is_fn_response_turn(turn):
            i += 1
            continue
        group, i, valid = [turn], i + 1, False
        while i < n:
            nxt = history[i]
            if _is_fn_call_turn(nxt):
                if i + 1 < n and _is_fn_response_turn(history[i + 1]):
                    group.extend((nxt, history[i + 1]))
                    i += 2
                    continue
                valid = False
                break
            elif nxt.get("role") == "model":
                group.append(nxt)
                i += 1
                valid = True
                break
            else:
                break
        if valid:
            if strip_tools and len(group) > 2:
                ut = " ".join(p["text"] for p in group[0].get("parts", []) if isinstance(p, dict) and p.get("text"))
                mt = " ".join(p["text"] for p in group[-1].get("parts", []) if isinstance(p, dict) and p.get("text") and not p.get("thought"))
                if ut and mt:
                    groups.append([{"role": "user", "parts": [{"text": ut}]}, {"role": "model", "parts": [{"text": mt}]}])
            else:
                groups.append(group)
    out: list[dict[str, Any]] = []
    for g in groups[-max(1, max_groups):]:
        out.extend(g)
    return out


class AIBrain:
    """Handles Tier 2 (Groq + Gemini Vision) and Tier 3 (Ollama Offline) with lean tool calling."""

    def __init__(self, get_config: Callable[[], dict[str, Any]], exec_tool_cb: Callable[[str, Any], str]):
        self.get_config = get_config
        self.exec_tool = exec_tool_cb
        self.gemini_history: list[dict[str, Any]] = []
        self.openai_messages: list[dict[str, Any]] = []
        self._last_gemini_model = ""
        self.last_engine_badge = "READY"

    def reset_memory(self) -> None:
        self.gemini_history.clear()
        self.openai_messages.clear()

    def record_tier1_exchange(self, user_text: str, reply: str) -> None:
        max_g = int(self.get_config().get("memory_turns", 6))
        self.gemini_history = sanitize_gemini_history(self.gemini_history, max_g)
        self.gemini_history.extend([{"role": "user", "parts": [{"text": user_text}]}, {"role": "model", "parts": [{"text": reply}]}])
        self.openai_messages.extend([{"role": "user", "content": user_text}, {"role": "assistant", "content": reply}])

    # Lean high-value tool set (~520 tokens total -> fast & never trips Groq 8K TPM!)
    def _lean_tool_specs(self, query: str) -> list[tuple[str, str, dict[str, Any] | None, list[str] | None]]:
        q = query.lower()
        specs: list[tuple[str, str, dict[str, Any] | None, list[str] | None]] = [
            ("open_app", "Open desktop/Store app by name", {"app_name": {"type": "string"}}, ["app_name"]),
            ("close_app", "Close app by name", {"app_name": {"type": "string"}}, ["app_name"]),
            ("set_volume", "Volume 0-100 or mute", {"level": {"type": "integer"}, "mute": {"type": "boolean"}}, None),
            ("set_brightness", "Brightness 10-100", {"level": {"type": "integer"}}, ["level"]),
            ("web_lookup", "Search live web facts/news", {"query": {"type": "string"}}, ["query"]),
            ("analyze_screen", "Look at live screen & answer question", {"question": {"type": "string"}}, ["question"]),
            ("play_youtube", "Auto-play song/video on YouTube", {"query": {"type": "string"}}, ["query"]),
            ("clipboard_tool", "Read or write Windows clipboard", {"action": {"type": "string", "enum": ["read", "write"]}, "text": {"type": "string"}}, ["action"]),
            ("manage_notes", "add, list, clear quick notes", {"action": {"type": "string", "enum": ["add", "list", "clear"]}, "content": {"type": "string"}}, ["action"]),
            ("remember_fact", "Save permanent user memory fact", {"fact": {"type": "string"}}, ["fact"]),
            ("create_desktop_file", "Save text/code to Desktop file", {"filename": {"type": "string"}, "content": {"type": "string"}}, ["filename", "content"]),
            ("send_whatsapp", "Send WhatsApp message to contact/phone", {"contact": {"type": "string"}, "message": {"type": "string"}}, ["contact", "message"]),
        ]
        # Attach specialized tools dynamically when query mentions them
        if any(k in q for k in ("btc", "eth", "sol", "crypto", "coin", "usdt", "price")):
            specs.append(("crypto_price", "Live USDT crypto price", {"symbol": {"type": "string"}}, ["symbol"]))
        if any(k in q for k in ("usd", "inr", "dollar", "rupee", "eur", "convert", "currency")):
            specs.append(("convert_currency", "Convert currency", {"amount": {"type": "number"}, "from_currency": {"type": "string"}, "to_currency": {"type": "string"}}, ["amount", "from_currency", "to_currency"]))
        if any(k in q for k in ("alarm", "remind", "timer", "wake")):
            specs.append(("set_alarm", "Set alarm HH:MM 24h", {"time_24h": {"type": "string"}, "label": {"type": "string"}}, ["time_24h"]))
            specs.append(("set_timer", "Countdown timer in seconds", {"seconds": {"type": "integer"}, "label": {"type": "string"}}, ["seconds"]))
        if any(k in q for k in ("file", "find", "read", "folder", "download")):
            specs.append(("find_files", "Find files by keyword", {"keyword": {"type": "string"}}, ["keyword"]))
            specs.append(("read_file_preview", "Read local text/code file", {"path": {"type": "string"}}, ["path"]))
        if any(k in q for k in ("type", "likh", "write into")):
            specs.append(("type_text", "Type text into focused window", {"text": {"type": "string"}}, ["text"]))
        if any(k in q for k in ("cmd", "powershell", "ping", "git", "ip", "command", "terminal")):
            specs.append(("run_safe_command", "Run PowerShell diagnostic", {"command": {"type": "string"}}, ["command"]))
        if any(k in q for k in ("weather", "mausam", "rain", "temp")):
            specs.append(("get_weather", "Live weather for city", {"city": {"type": "string"}}, None))
        return specs

    def _openai_tools(self, query: str) -> list[dict[str, Any]]:
        return [
            {"type": "function", "function": {"name": n, "description": d, "parameters": {"type": "object", "properties": p or {}, "required": r or []}}}
            for n, d, p, r in self._lean_tool_specs(query)
        ]

    def _gemini_declarations(self, query: str) -> list[dict[str, Any]]:
        decls = []
        for n, d, p, r in self._lean_tool_specs(query):
            item: dict[str, Any] = {"name": n, "description": d}
            if p:
                gp = {k: {**{"type": v["type"].upper()}, **({"enum": v["enum"]} if "enum" in v else {})} for k, v in p.items()}
                item["parameters"] = {"type": "OBJECT", "properties": gp, **({"required": r} if r else {})}
            decls.append(item)
        return decls

    # --- Gemini 3 REST Engine (Native AQ. Auth Key + x-goog-api-key) ---
    def _thinking_config_for(self, model: str, fast_mode: bool) -> dict[str, Any] | None:
        ml = model.lower()
        if "gemini-3" not in ml and "gemini-4" not in ml:
            return None
        return {"thinkingLevel": "low" if fast_mode else "medium"} if ("3.8" in ml or "gemini-4" in ml or "pro" in ml) else {"thinkingLevel": "minimal" if fast_mode else "low"}

    def _gemini_post_single(self, model: str, payload: dict[str, Any]) -> dict[str, Any]:
        cfg = self.get_config()
        key = (cfg.get("gemini_api_key") or "").strip()
        if not key:
            raise ValueError("Gemini API key is empty.")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{urllib.parse.quote(model)}:generateContent"
        body = json.loads(json.dumps(payload))
        tc = self._thinking_config_for(model, bool(cfg.get("fast_mode", True)))
        if tc:
            body.setdefault("generationConfig", {})["thinkingConfig"] = tc
        elif "generationConfig" in body:
            body["generationConfig"].pop("thinkingConfig", None)
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json", "x-goog-api-key": key}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=50) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_text = e.read().decode("utf-8", errors="ignore")
            if e.code == 400 and "thinking" in err_text.lower() and "generationConfig" in body:
                body["generationConfig"].pop("thinkingConfig", None)
                with urllib.request.urlopen(urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json", "x-goog-api-key": key}, method="POST"), timeout=50) as r2:
                    return json.loads(r2.read().decode("utf-8"))
            e.err_body = err_text  # type: ignore[attr-defined]
            raise

    def _gemini_post_with_failover(self, preferred_model: str, payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
        cfg = self.get_config()
        cands = [preferred_model] if ("gemini-3" in preferred_model.lower() or "gemini-4" in preferred_model.lower()) else []
        for m in GEMINI_MODEL_POOL:
            if m not in cands:
                cands.append(m)
        if not cfg.get("auto_failover", True):
            cands = cands[:1]
        last_err: Exception | None = None
        for idx, model in enumerate(cands):
            try:
                return self._gemini_post_single(model, payload), model
            except urllib.error.HTTPError as e:
                last_err = RuntimeError(f"Gemini HTTP {e.code} ({model}): {getattr(e, 'err_body', '')[:240]}")
                if e.code in {404, 429, 500, 503} and idx + 1 < len(cands):
                    continue
                raise last_err from e
        raise last_err or RuntimeError("Gemini failed.")

    def _extract_gemini_text(self, data: dict[str, Any]) -> str:
        cands = data.get("candidates") or []
        parts = (cands[0].get("content") or {}).get("parts") or [] if cands else []
        return strip_thinking("".join(p["text"] for p in parts if isinstance(p, dict) and p.get("text") and not p.get("thought")))

    # --- Dedicated Multimodal Screen Vision (Gemini 3 -> Ollama qwen3-vl Fallback) ---
    def analyze_screen(self, question: str) -> str:
        if not HAS_VISION:
            return "Install mss & pillow for screen vision."
        t0 = time.time()
        cfg = self.get_config()
        with mss.mss() as sct:
            raw = sct.grab(sct.monitors[1])
            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        img.thumbnail((1280, 720))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=82)
        b64 = base64.b64encode(buf.getvalue()).decode("utf-8")

        gemini_key = (cfg.get("gemini_api_key") or "").strip()
        vision_model = cfg.get("vision_model", "gemini-3.5-flash-lite")

        if cfg.get("provider") != "ollama" and gemini_key:
            v_target = vision_model if "gemini-3" in vision_model.lower() else "gemini-3.5-flash-lite"
            body = {
                "contents": [{"role": "user", "parts": [{"text": f"Analyze this laptop screenshot concisely and answer: {question}"}, {"inlineData": {"mimeType": "image/jpeg", "data": b64}}]}],
                "generationConfig": {"maxOutputTokens": 650},
            }
            try:
                data, used = self._gemini_post_with_failover(v_target, body)
                self.last_engine_badge = f"GEMINI VISION ({used}) · {int((time.time() - t0)*1000)}ms"
                return self._extract_gemini_text(data) or "No visual response."
            except Exception as exc:
                if not cfg.get("ollama_fallback", True):
                    return f"Gemini Vision error: {exc}"

        # Ollama Vision fallback (with GPU/VRAM safety check)
        ov = vision_model if "vl" in vision_model.lower() else "qwen3-vl:8b-instruct"
        try:
            host = cfg.get("ollama_host", "http://localhost:11434").rstrip("/")
            body = {"model": ov, "messages": [{"role": "user", "content": f"Answer concisely from screenshot: {question}", "images": [b64]}], "stream": False, "keep_alive": "3m", "options": {"num_ctx": 3072}}
            with urllib.request.urlopen(urllib.request.Request(f"{host}/api/chat", data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST"), timeout=90) as resp:
                self.last_engine_badge = f"OLLAMA VISION ({ov}) · {int((time.time() - t0)*1000)}ms"
                return strip_thinking(json.loads(resp.read().decode("utf-8")).get("message", {}).get("content", "")) or "No response."
        except Exception as exc:
            return f"Vision unavailable: {exc}"

    def _try_recover_groq_tool_error(self, err_str: str) -> str | None:
        m = re.search(r"<function=([a-zA-Z0-9_]+)[>=,\s]*(\{.*?\})\s*</function>", err_str, flags=re.DOTALL)
        if m:
            res = self.exec_tool(m.group(1), m.group(2))
            if not res.startswith("Unknown tool:"):
                return res
        return None

    def _run_openai_compat(self, user_text: str, label: str, base_url: str, api_key: str, pool: list[str], status_cb, token_cb) -> str:
        if not HAS_OPENAI:
            raise RuntimeError("Install openai package: pip install openai")
        t0 = time.time()
        cfg = self.get_config()
        sys_msg = {"role": "system", "content": build_system_prompt(cfg)}
        max_hist = int(cfg.get("memory_turns", 6)) * 2
        if len(self.openai_messages) > max_hist:
            self.openai_messages = self.openai_messages[-max_hist:]
            while self.openai_messages and self.openai_messages[0].get("role") != "user":
                self.openai_messages.pop(0)

        snap = len(self.openai_messages)
        self.openai_messages.append({"role": "user", "content": user_text})
        tools = self._openai_tools(user_text)
        client = OpenAI(base_url=base_url, api_key=api_key, timeout=40.0)

        try:
            for idx, model in enumerate(pool):
                try:
                    for _ in range(4):
                        if status_cb:
                            status_cb("THINKING", f"{label} ({model.split('/')[-1]})...")
                        resp = client.chat.completions.create(
                            model=model, messages=[sys_msg] + self.openai_messages,
                            tools=tools, tool_choice="auto", max_tokens=700,
                        )
                        msg = resp.choices[0].message
                        tcs = getattr(msg, "tool_calls", None)
                        if tcs:
                            self.openai_messages.append({
                                "role": "assistant", "content": msg.content or "",
                                "tool_calls": [{"id": tc.id, "type": "function", "function": {"name": tc.function.name, "arguments": tc.function.arguments or "{}"}} for tc in tcs],
                            })
                            for tc in tcs:
                                if status_cb:
                                    status_cb("THINKING", f"Running {tc.function.name}...")
                                res = self.exec_tool(tc.function.name, tc.function.arguments or "{}")
                                self.openai_messages.append({"role": "tool", "tool_call_id": tc.id, "name": tc.function.name, "content": res})
                            continue
                        final = strip_thinking(msg.content or "")
                        if token_cb and final:
                            token_cb(final)
                        self.openai_messages.append({"role": "assistant", "content": final})
                        self.last_engine_badge = f"{label} ({model.split('/')[-1]}) · {int((time.time() - t0)*1000)}ms"
                        return final or "Done."
                    return "Done."
                except Exception as exc:
                    err_s = str(exc)
                    if "tool_use_failed" in err_s:
                        rec = self._try_recover_groq_tool_error(err_s)
                        if rec:
                            del self.openai_messages[snap + 1:]
                            self.openai_messages.append({"role": "assistant", "content": rec})
                            if token_cb:
                                token_cb(rec)
                            self.last_engine_badge = f"{label} RECOVERED · {int((time.time() - t0)*1000)}ms"
                            return rec
                    del self.openai_messages[snap + 1:]
                    if idx + 1 < len(pool) and any(c in err_s for c in ("429", "404", "503", "500", "rate", "decommissioned", "tool_use_failed")):
                        continue
                    raise
            raise RuntimeError(f"All {label} models failed.")
        except Exception:
            del self.openai_messages[snap:]
            raise

    def _run_gemini(self, user_parts: list[dict[str, Any]], query_hint: str, status_cb, token_cb, compact_text: str | None = None) -> str:
        t0 = time.time()
        cfg = self.get_config()
        model = cfg["chat_model"] if "gemini-3" in cfg.get("chat_model", "").lower() else "gemini-3.5-flash-lite"
        switched = bool(self._last_gemini_model and self._last_gemini_model != model)
        self.gemini_history = sanitize_gemini_history(self.gemini_history, int(cfg.get("memory_turns", 6)), strip_tools=switched)
        snap = len(self.gemini_history)
        self.gemini_history.append({"role": "user", "parts": user_parts})
        tools = [{"functionDeclarations": self._gemini_declarations(query_hint)}]
        sys_prompt = build_system_prompt(cfg)

        try:
            active = model
            for _ in range(4):
                if status_cb:
                    status_cb("THINKING", f"Gemini ({active})...")
                data, used = self._gemini_post_with_failover(active, {
                    "systemInstruction": {"parts": [{"text": sys_prompt}]},
                    "contents": self.gemini_history,
                    "tools": tools,
                    "generationConfig": {"maxOutputTokens": 850},
                })
                active = used
                self._last_gemini_model = used
                cands = data.get("candidates") or []
                if not cands:
                    del self.gemini_history[snap:]
                    return "No response from Gemini."
                parts = (cands[0].get("content") or {}).get("parts") or []
                self.gemini_history.append({"role": "model", "parts": parts})

                fn_calls = [p["functionCall"] for p in parts if isinstance(p, dict) and "functionCall" in p]
                if fn_calls:
                    rparts = []
                    for fc in fn_calls:
                        fn_name = fc.get("name", "")
                        if status_cb:
                            status_cb("THINKING", f"Running {fn_name}...")
                        res = self.exec_tool(fn_name, fc.get("args") or {})
                        fr: dict[str, Any] = {"name": fn_name, "response": {"result": res}}
                        if fc.get("id"):
                            fr["id"] = fc["id"]
                        rparts.append({"functionResponse": fr})
                    self.gemini_history.append({"role": "user", "parts": rparts})
                    continue

                final = self._extract_gemini_text(data)
                if token_cb and final:
                    token_cb(final)
                if compact_text:
                    for item in reversed(self.gemini_history[snap:]):
                        if item.get("role") == "user" and any("inlineData" in p for p in item.get("parts", [])):
                            item["parts"] = [{"text": compact_text}]
                            break
                self.last_engine_badge = f"GEMINI ({active}) · {int((time.time() - t0)*1000)}ms"
                return final or "Done."
            del self.gemini_history[snap:]
            return "Completed actions."
        except Exception:
            del self.gemini_history[snap:]
            raise

    def _run_ollama(self, user_text: str, status_cb, token_cb, fallback_model: str | None = None) -> str:
        # GPU/VRAM Guard: don't starve a running game or GPU render by loading a 9B model!
        util, _, free_gb = read_gpu_metrics()
        if fallback_model and (util >= 75 or (free_gb > 0 and free_gb < 2.2)):
            raise RuntimeError("Skipped local Ollama backup because GPU/VRAM is busy.")
        t0 = time.time()
        cfg = self.get_config()
        model = fallback_model or cfg["chat_model"]
        sys_msg = {"role": "system", "content": build_system_prompt(cfg)}
        max_hist = int(cfg.get("memory_turns", 6)) * 2
        if len(self.openai_messages) > max_hist:
            self.openai_messages = self.openai_messages[-max_hist:]
        snap = len(self.openai_messages)
        self.openai_messages.append({"role": "user", "content": user_text})
        tools = self._openai_tools(user_text)
        host = cfg.get("ollama_host", "http://localhost:11434").rstrip("/")

        try:
            for _ in range(4):
                if status_cb:
                    status_cb("THINKING", f"Ollama ({model})...")
                payload: dict[str, Any] = {
                    "model": model, "messages": [sys_msg] + self.openai_messages, "tools": tools,
                    "stream": True, "keep_alive": "20m", "options": {"num_ctx": int(cfg.get("num_ctx", 3072)), "temperature": 0.4},
                }
                if cfg.get("fast_mode", True):
                    payload["think"] = False

                def _post(b):
                    return urllib.request.urlopen(urllib.request.Request(f"{host}/api/chat", data=json.dumps(b).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST"), timeout=90)

                try:
                    resp = _post(payload)
                except urllib.error.HTTPError as e:
                    if e.code == 400:
                        payload.pop("think", None)
                        try:
                            resp = _post(payload)
                        except urllib.error.HTTPError:
                            payload.pop("tools", None)
                            resp = _post(payload)
                    else:
                        raise

                full_text, tcs, in_think = [], [], False
                with resp:
                    for line in resp:
                        if not line:
                            continue
                        m = json.loads(line.decode("utf-8")).get("message") or {}
                        if m.get("tool_calls"):
                            tcs.extend(m["tool_calls"])
                        piece = m.get("content") or ""
                        if piece:
                            if "<think>" in piece:
                                in_think = True
                            if not in_think:
                                full_text.append(piece)
                                if token_cb:
                                    token_cb(piece)
                            if "</think>" in piece:
                                in_think = False
                                after = piece.split("</think>", 1)[1]
                                if after:
                                    full_text.append(after)
                                    if token_cb:
                                        token_cb(after)

                text = strip_thinking("".join(full_text))
                if tcs:
                    self.openai_messages.append({"role": "assistant", "content": text, "tool_calls": tcs})
                    for tc in tcs:
                        fi = tc.get("function", {})
                        fn_name = fi.get("name", "")
                        if status_cb:
                            status_cb("THINKING", f"Running {fn_name}...")
                        self.openai_messages.append({"role": "tool", "content": self.exec_tool(fn_name, fi.get("arguments", {}))})
                    continue
                self.openai_messages.append({"role": "assistant", "content": text})
                self.last_engine_badge = f"OLLAMA ({model}) · {int((time.time() - t0)*1000)}ms"
                return text or "Done."
            return "Done."
        except Exception:
            del self.openai_messages[snap:]
            raise

    # --- Master Tier 2 -> Tier 3 Cascade ---
    def ask_audio(self, wav_bytes: bytes, status_cb=None, token_cb=None) -> str:
        parts = [
            {"text": "User spoke this command (English/Hindi/Hinglish). Understand intent, run any needed tools, answer concisely."},
            {"inlineData": {"mimeType": "audio/wav", "data": base64.b64encode(wav_bytes).decode("utf-8")}},
        ]
        return self._run_gemini(parts, "voice", status_cb, token_cb, compact_text="[Voice command]")

    def ask(self, user_text: str, status_cb=None, token_cb=None, raw_wav: bytes | None = None) -> str:
        cfg = self.get_config()
        provider = cfg.get("provider", "hybrid")
        groq_key = (cfg.get("groq_api_key") or "").strip()
        gemini_key = (cfg.get("gemini_api_key") or "").strip()
        other_key = (cfg.get("other_api_key") or "").strip()

        if provider in {"hybrid", "groq"}:
            if groq_key:
                pool = [cfg["chat_model"]] if cfg.get("chat_model") in GROQ_MODEL_POOL else []
                pool += [m for m in GROQ_MODEL_POOL if m not in pool]
                try:
                    return self._run_openai_compat(user_text, "GROQ", "https://api.groq.com/openai/v1", groq_key, pool, status_cb, token_cb)
                except Exception as exc:
                    if not (cfg.get("auto_failover", True) and gemini_key):
                        if cfg.get("ollama_fallback", True):
                            try:
                                return self._run_ollama(user_text, status_cb, token_cb, fallback_model="mimo-v2.6:9b")
                            except Exception:
                                pass
                        raise exc
                    if status_cb:
                        status_cb("THINKING", "Groq busy -> Gemini failover...")
            if gemini_key:
                try:
                    return self.ask_audio(raw_wav, status_cb, token_cb) if raw_wav else self._run_gemini([{"text": user_text}], user_text, status_cb, token_cb)
                except Exception as exc:
                    if cfg.get("ollama_fallback", True):
                        try:
                            return self._run_ollama(user_text, status_cb, token_cb, fallback_model="mimo-v2.6:9b")
                        except Exception:
                            pass
                    raise exc
            if cfg.get("ollama_fallback", True):
                return self._run_ollama(user_text, status_cb, token_cb, fallback_model="mimo-v2.6:9b")
            raise ValueError("Add your free Groq key (console.groq.com) or Gemini AQ. key in Settings.")

        if provider == "gemini":
            try:
                return self.ask_audio(raw_wav, status_cb, token_cb) if raw_wav else self._run_gemini([{"text": user_text}], user_text, status_cb, token_cb)
            except Exception as exc:
                if cfg.get("ollama_fallback", True) and not raw_wav:
                    try:
                        return self._run_ollama(user_text, status_cb, token_cb, fallback_model="mimo-v2.6:9b")
                    except Exception:
                        pass
                raise exc

        if provider in {"cerebras", "openrouter"}:
            base = cfg.get("base_url") or PROVIDER_PRESETS[provider]["base_url"]
            pool = [cfg["chat_model"]] + [m for m in PROVIDER_PRESETS[provider]["models"] if m != cfg["chat_model"]]
            return self._run_openai_compat(user_text, provider.upper(), base, other_key, pool, status_cb, token_cb)

        return self._run_ollama(user_text, status_cb, token_cb)
