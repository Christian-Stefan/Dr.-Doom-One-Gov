"""Server-side GreenPT (EU) Decision Explainer — Key stays strictly in environment memory."""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_URL = os.environ.get("GREENPT_BASE_URL", "https://api.greenpt.ai/v1").rstrip("/")
FALLBACK_MODELS = ("green-l-raw", "deepseek-v4.1-flash-1017", "glm-5.3-flash", "green-r-raw")
_CACHED_MODEL: str | None = None


def _get_api_key() -> str | None:
    key = os.environ.get("GREENPT_API_KEY", "").strip()
    if key:
        return key
    env_file = Path(__file__).resolve().parents[1] / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("GREENPT_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def is_configured() -> bool:
    return bool(_get_api_key())


def _http_call(url: str, key: str, payload: dict | None = None, timeout: float = 20.0) -> tuple[int, object]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "User-Agent": "OneGov-Broker-Demo/1.0",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"error": raw[:200] or f"HTTP {e.code}"}
    except Exception as e:
        return 503, {"error": f"Network error reaching GreenPT: {type(e).__name__}: {e}"}


def _extract_error(body: object, code: int) -> str:
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err)
        if err:
            return str(err)
        for k in ("detail", "message"):
            if body.get(k):
                return str(body[k])
    return f"HTTP {code}"


def _extract_text(body: object) -> str | None:
    if not isinstance(body, dict):
        return None
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    msg = choices[0].get("message")
    if not isinstance(msg, dict):
        return None
    # Prefer final answer; fall back to reasoning_content only if content is null/empty
    content = (msg.get("content") or "").strip()
    if content:
        return content
    reasoning = (msg.get("reasoning_content") or "").strip()
    return reasoning or None


def _discover_chat_models(key: str) -> list[str]:
    code, body = _http_call(f"{BASE_URL}/models", key, payload=None, timeout=6.0)
    if code != 200 or not isinstance(body, dict):
        return []
    found = []
    for m in body.get("data", []):
        if isinstance(m, dict):
            mid = str(m.get("id", "")).strip()
            if mid and not any(x in mid.lower() for x in ("embed", "rerank", "whisper", "stt", "tts", "ocr")):
                found.append(mid)
    # Prefer fast non-reasoning models first, then flash models
    found.sort(key=lambda s: (0 if "green-l" in s.lower() else 1 if "flash" in s.lower() else 2, s))
    return found


def explain_decision(decision: dict) -> tuple[int, dict]:
    """Return a concise, jury-ready explanation of one routing decision via GreenPT."""
    global _CACHED_MODEL
    try:
        key = _get_api_key()
        if not key:
            return 503, {"error": "GREENPT_API_KEY is not set in the server terminal."}

        safe_meta = {k: v for k, v in (decision or {}).items() if k not in ("prompt", "messages", "reply")}
        system_msg = (
            "You are an auditor for a Dutch government Federated Inference Network (Broker 1 & Broker 2). "
            "Reply directly with 2-3 ultra-concise bullet points (max 65 words total) explaining why this "
            "routing decision was made. Cite the decisive factor (legal boundary/data class, local-first, "
            "85% load cap, priority tier, cost score, or Broker 2 escalation). Never invent facts."
        )
        user_msg = f"Explain this routing decision:\n{json.dumps(safe_meta, ensure_ascii=False)}"

        preferred = os.environ.get("GREENPT_MODEL", "").strip()
        ordered: list[str] = []
        for m in (_CACHED_MODEL, preferred):
            if m and m not in ordered:
                ordered.append(m)
        if not ordered:
            for m in _discover_chat_models(key):
                if m not in ordered:
                    ordered.append(m)
        for m in FALLBACK_MODELS:
            if m not in ordered:
                ordered.append(m)

        t0 = time.perf_counter()
        last_code, last_err = 500, "No GreenPT model returned text"

        for model_id in ordered[:4]:
            payload = {
                "model": model_id,
                "messages": [
                    {"role": "system", "content": system_msg},
                    {"role": "user", "content": user_msg},
                ],
                "max_tokens": 800,
                "temperature": 0.2,
            }
            code, body = _http_call(f"{BASE_URL}/chat/completions", key, payload=payload)
            text = _extract_text(body) if code == 200 else None
            if code == 200 and text:
                _CACHED_MODEL = model_id
                ms = round((time.perf_counter() - t0) * 1000)
                print(f"[GREENPT OK] model={model_id} | {ms}ms")
                return 200, {
                    "explanation": text,
                    "model": body.get("model", model_id) if isinstance(body, dict) else model_id,
                    "latency_ms": ms,
                    "impact": body.get("impact") if isinstance(body, dict) else None,
                }
            last_code = code
            last_err = _extract_error(body, code)
            print(f"[GREENPT RETRY] model={model_id} -> {code}: {last_err}")
            if code in (401, 402, 403, 429):
                break

        return last_code, {"error": f"GreenPT error ({last_code}): {last_err}"}
    except Exception as exc:
        print(f"[GREENPT EXCEPTION] {type(exc).__name__}: {exc}")
        return 500, {"error": f"Explainer internal error: {type(exc).__name__}: {exc}"}