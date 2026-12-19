#!/usr/bin/env python3
"""_shared/vision_fallback.py — Tier-2 text model + Tier-3 vision fallback.

Locked cost policy (Step 4):
  * Tier-2 DOM-text fallback uses ``FAST_MODEL`` only and NEVER calls the
    strong-quota endpoint (zero strong-quota burn).
  * Tier-3 vision is attempted ONLY after Tier-1 and Tier-2 both failed, and
    MUST call Brain ``QUOTA_CHECK`` with ``stage='browser_vision_tier3'``
    first. If denied (or the check cannot be confirmed), NO vision model call
    happens and the caller gets ``{ok:false, code:'VISION_QUOTA_EXHAUSTED'}``.

Model transport is intentionally pluggable/deterministic for tests:
  * pass ``transport=<callable>`` directly, or
  * set ``CP_MODEL_TRANSPORT_CMD`` to a shell command that reads the JSON
    request on stdin and prints a JSON response on stdout.
When neither is configured the call fails closed as ``model_transport_unavailable``
(no hidden network / no live LLM call). Tests use local fakes only.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

HERE = Path(__file__).resolve().parent
CALLBACK = HERE / "callback.sh"
ROOT = HERE.parent
SYSTEM_PROMPT = (ROOT / ".opencode" / "skills" / "browser-agent" /
                 "system_prompts" / "03_VISION_FALLBACK_SYSTEM_PROMPT.md")

VISION_STAGE = "browser_vision_tier3"
DEFAULT_FAST_MODEL = "opencode/deepseek-v4.1-flash-free"
DEFAULT_VISION_MODEL = "google/gemini-3.8-flash"
FAST_FALLBACK_HINT = "opencode/deepseek-v4.1-flash-free,google/gemini-3.5-flash-lite"
SELECTOR_MAX = 200


def _env(name: str) -> str:
    return str(os.environ.get(name) or "").strip()


def fast_model() -> str:
    """Tier-2 model id: always the FAST model, never the strong model."""
    return _env("FAST_MODEL") or DEFAULT_FAST_MODEL


def vision_model() -> str:
    """Tier-3 model id (strong/vision capable; quota-checked separately)."""
    return _env("VISION_MODEL") or _env("STRONG_MODEL") or DEFAULT_VISION_MODEL


def clean_selector(value: Any) -> str:
    text = " ".join(str(value or "").replace("\r", " ").replace("\n", " ").split())
    text = text.strip().strip('"\'`')[:SELECTOR_MAX]
    if not text:
        return ""
    if text.lower().startswith(("javascript:", "data:", "file:", "chrome:")):
        return ""
    return text


def _parse_json_text(text: Any) -> Optional[Dict[str, Any]]:
    raw = str(text or "").strip()
    if not raw:
        return None
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    # Best-effort: first balanced-looking {...} block.
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(raw[start:end + 1])
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return None


def normalize_model_result(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        for key in ("result", "data"):
            if isinstance(raw.get(key), dict) and not any(
                    k in raw for k in ("selector", "element_description", "text", "output")):
                merged = dict(raw)
                merged.update(raw[key])
                raw = merged
                break
        for text_key in ("text", "output", "content", "message"):
            if isinstance(raw.get(text_key), str):
                parsed = _parse_json_text(raw.get(text_key))
                if parsed is not None:
                    merged = dict(raw)
                    merged.update(parsed)
                    return merged
        return raw
    if isinstance(raw, str):
        parsed = _parse_json_text(raw)
        if parsed is not None:
            return parsed
        return {"text": raw}
    return {}


def _default_transport(payload: Dict[str, Any], timeout: float = 90.0) -> Dict[str, Any]:
    cmd = _env("CP_MODEL_TRANSPORT_CMD")
    if not cmd:
        return {"ok": False, "error": "model_transport_unavailable"}
    try:
        proc = subprocess.run(
            cmd, shell=True, input=json.dumps(payload), text=True,
            capture_output=True, timeout=timeout,
        )
    except Exception:
        return {"ok": False, "error": "model_transport_failed"}
    if proc.returncode != 0:
        return {"ok": False, "error": "model_transport_exit_%d" % proc.returncode}
    raw = (proc.stdout or "").strip()
    if not raw:
        return {"ok": False, "error": "model_transport_empty"}
    return normalize_model_result(raw)


def call_transport(payload: Dict[str, Any],
                   transport: Optional[Callable[[Dict[str, Any]], Any]] = None) -> Dict[str, Any]:
    if transport is None:
        return _default_transport(payload)
    try:
        raw = transport(dict(payload))
    except Exception:
        return {"ok": False, "error": "model_transport_failed"}
    result = normalize_model_result(raw)
    if not isinstance(result, dict):
        return {"ok": False, "error": "model_transport_invalid"}
    return result


def quota_check(stage: str = VISION_STAGE, task_id: str = "",
                run_id: str = "", timeout: float = 45.0,
                callback: Optional[str] = None) -> Dict[str, Any]:
    """Ask the Brain QUOTA_CHECK before any Tier-3 vision model call.

    Fails closed: only an explicit ``allowed: true`` permits the vision call.
    """
    st = str(stage or VISION_STAGE).strip() or VISION_STAGE
    cb = callback or str(CALLBACK)
    result: Dict[str, Any] = {
        "status": "error", "event": "QUOTA_CHECK", "allowed": False,
        "reason": "QUOTA_CHECK_FAILED", "stage": st,
        "strong_calls": 0, "cap": 0,
    }
    if not Path(cb).is_file():
        return result
    payload = {"event_type": "QUOTA_CHECK", "stage": st}
    if task_id:
        payload["task_id"] = str(task_id)[:120]
    if run_id:
        payload["run_id"] = str(run_id)[:120]
    env = dict(os.environ)
    env["CALLBACK_POST_JSON"] = "1"
    env.pop("VERCEL_URL", None)
    try:
        proc = subprocess.run(
            ["bash", cb, "post", json.dumps(payload)],
            cwd=str(ROOT), env=env, capture_output=True, text=True,
            timeout=timeout,
        )
    except Exception:
        return result
    info: Optional[Dict[str, Any]] = None
    for line in (proc.stdout or "").splitlines():
        if line.startswith("CALLBACK_JSON="):
            try:
                parsed = json.loads(line.split("=", 1)[1])
                if isinstance(parsed, dict):
                    info = parsed
            except Exception:
                info = None
    if proc.returncode != 0 or not isinstance(info, dict):
        return result
    allowed = info.get("allowed") is True
    out = {
        "status": "success" if info.get("status") in ("success", None) else str(info.get("status")),
        "event": str(info.get("event") or "QUOTA_CHECK"),
        "allowed": allowed,
        "reason": str(info.get("reason") or ("" if allowed else "STRONG_QUOTA_EXCEEDED")),
        "stage": st,
        "strong_calls": int(info.get("strong_calls") or 0),
        "cap": int(info.get("cap") or 0),
    }
    return out


def tier2_identify(dom_text: Any, intent: Any, action: Any,
                   transport: Optional[Callable[[Dict[str, Any]], Any]] = None,
                   site_name: str = "", model: Optional[str] = None) -> Dict[str, Any]:
    """Text-only DOM fallback. FAST_MODEL only; ZERO Brain quota call."""
    model_id = str(model or fast_model())
    dom = str(dom_text or "")[:24000]
    if not dom.strip():
        return {"ok": False, "tier": 2, "reason": "dom_empty", "model": model_id}
    payload = {
        "kind": "browser_tier2_text",
        "model": model_id,
        "fast_fallback_hint": FAST_FALLBACK_HINT,
        "site_name": str(site_name or ""),
        "action": str(action or "").strip().lower(),
        "intent": str(intent or "")[:240],
        "dom_text": dom,
        "instruction": (
            "Identify a CSS selector for the intended action from this page "
            "structure. Return JSON only: "
            '{"selector":"...","confidence":"high|medium|low"}'
        ),
    }
    result = call_transport(payload, transport)
    if result.get("ok") is False:
        return {"ok": False, "tier": 2, "model": model_id,
                "reason": str(result.get("error") or result.get("reason") or "transport_error")[:160]}
    selector = clean_selector(result.get("selector") or result.get("target_selector"))
    if not selector:
        return {"ok": False, "tier": 2, "model": model_id, "reason": "no_selector"}
    return {
        "ok": True, "tier": 2, "model": model_id, "selector": selector,
        "confidence": str(result.get("confidence") or "medium")[:20],
    }


def _vision_prompt_text() -> str:
    try:
        return SYSTEM_PROMPT.read_text(encoding="utf-8")[:8000]
    except OSError:
        return "Return JSON only with element_description/approx_location/action/confidence."


def vision_identify(screenshot_b64: Any, intent: Any, action: Any,
                    task_id: str = "", run_id: str = "", site_name: str = "",
                    stage: str = VISION_STAGE,
                    transport: Optional[Callable[[Dict[str, Any]], Any]] = None,
                    quota_checker: Optional[Callable[..., Dict[str, Any]]] = None,
                    quota_checked: bool = False,
                    model: Optional[str] = None) -> Dict[str, Any]:
    """Tier-3 vision locate. Enforces QUOTA_CHECK unless caller already did it."""
    if not quota_checked:
        checker = quota_checker or quota_check
        try:
            qinfo = checker(stage=stage, task_id=task_id, run_id=run_id)
        except Exception:
            qinfo = {"allowed": False, "reason": "QUOTA_CHECK_FAILED"}
        if not isinstance(qinfo, dict) or qinfo.get("allowed") is not True:
            return {
                "ok": False, "tier": 3, "code": "VISION_QUOTA_EXHAUSTED",
                "reason": str((qinfo or {}).get("reason") or "STRONG_QUOTA_EXCEEDED")[:120],
                "quota_denied": True, "stage": stage,
            }
    shot = str(screenshot_b64 or "").strip()
    if not shot:
        return {"ok": False, "tier": 3, "reason": "screenshot_unavailable",
                "model": str(model or vision_model())}
    model_id = str(model or vision_model())
    payload = {
        "kind": "browser_vision_tier3",
        "model": model_id,
        "stage": stage,
        "task_id": str(task_id or "")[:120],
        "site_name": str(site_name or ""),
        "action": str(action or "").strip().lower(),
        "intent": str(intent or "")[:240],
        "screenshot_b64": shot,
        "system_prompt": _vision_prompt_text(),
        "instruction": (
            "Locate the element for the intended action in the screenshot. "
            "Return structured JSON only: "
            '{"element_description":"...","approx_location":"...",'
            '"action":"click|type|scroll_then_click","confidence":"high|medium|low"}'
            ' (optionally include selector or normalized x,y when known).'
        ),
    }
    result = call_transport(payload, transport)
    if result.get("ok") is False:
        return {"ok": False, "tier": 3, "model": model_id,
                "reason": str(result.get("error") or result.get("reason") or "transport_error")[:160]}
    selected_action = str(result.get("action") or action or "click").strip().lower()
    if selected_action not in ("click", "type", "scroll_then_click"):
        selected_action = "click"
    confidence = str(result.get("confidence") or "medium").strip().lower()
    if confidence not in ("high", "medium", "low"):
        confidence = "medium"
    out: Dict[str, Any] = {
        "ok": True, "tier": 3, "model": model_id,
        "element_description": str(result.get("element_description") or "")[:200],
        "approx_location": str(result.get("approx_location") or "")[:200],
        "action": selected_action,
        "confidence": confidence,
    }
    selector = clean_selector(result.get("selector") or result.get("target_selector"))
    if selector:
        out["selector"] = selector
    for coord in ("x", "y"):
        if result.get(coord) is not None:
            try:
                val = float(result.get(coord))
                if 0.0 <= val <= 1.0:
                    out[coord] = val
            except (TypeError, ValueError):
                pass
    if confidence == "low":
        out.update({
            "ok": False, "code": "VISION_LOW_CONFIDENCE",
            "reason": "low confidence vision result; human pause required",
        })
        return out
    if not out.get("selector") and not ("x" in out and "y" in out):
        out.update({"ok": False, "code": "VISION_UNACTIONABLE",
                    "reason": "vision result had no selector or coordinates"})
    return out
