#!/usr/bin/env python3
"""_shared/cp_ladder.py — 3-tier browser action execution ladder.

Order (never skip tiers):
  1. Tier 1 — DOM/CDP direct using known selectors from site guidance.
  2. Tier 2 — text-model fallback on DOM text (FAST_MODEL only, zero Brain
              quota call, zero screenshot).
  3. Tier 3 — vision fallback ONLY after Tier-1 AND Tier-2 both failed;
              Brain QUOTA_CHECK(stage='browser_vision_tier3') MUST allow first.
              Denied -> {ok:false, code:'VISION_QUOTA_EXHAUSTED'} and no model
              call / no screenshot capture.

The module is transport-agnostic: control_plane.py supplies async CDP hooks,
tests supply deterministic fakes. Runtime learning is persisted by
site_guidance.py under <profile>/site_guidance/<site>.json.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
from typing import Any, Awaitable, Callable, Dict, List, Optional

import site_guidance
import vision_fallback

LADDER_ACTIONS = ("click", "type", "submit", "download", "read_dom", "screenshot")
SELECTOR_ACTIONS = ("click", "type", "submit", "download")


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _hook_result_ok(result: Any) -> bool:
    if isinstance(result, dict):
        if "ok" in result:
            return bool(result.get("ok"))
        return str(result.get("status") or "").strip().lower() == "ok"
    return bool(result)


def _hook_error(result: Any) -> str:
    if isinstance(result, dict):
        return str(result.get("error") or result.get("code") or "")[:120]
    return ""


def _clean_xy(data: Dict[str, Any]) -> Optional[tuple]:
    try:
        x = float(data.get("x"))
        y = float(data.get("y"))
    except (TypeError, ValueError):
        return None
    if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
        return None
    return x, y


def _base_result(site: str, action: str, intent: str) -> Dict[str, Any]:
    return {
        "ok": False,
        "tier": 0,
        "tier_attempted": 0,
        "tier1_hit": False,
        "tier2_hit": False,
        "tier3_hit": False,
        "ladder_failure": False,
        "quota_denied": False,
        "code": "",
        "error": "",
        "reason": "",
        "selector": "",
        "site_name": site,
        "intent": intent,
        "action": action,
        "guidance_updated": False,
        "guidance_updates": [],
        "steps": [],
    }


def _finish_failure(res: Dict[str, Any], tier: int, code: str,
                    reason: str = "") -> Dict[str, Any]:
    res["ok"] = False
    res["tier"] = tier
    res["tier_attempted"] = max(int(res.get("tier_attempted") or 0), tier)
    res["ladder_failure"] = True
    res["code"] = code
    res["error"] = code
    if reason:
        res["reason"] = str(reason)[:200]
    return res


async def _call_quota_checker(checker: Optional[Callable[..., Any]],
                              task_id: str, run_id: str) -> Dict[str, Any]:
    stage = vision_fallback.VISION_STAGE
    if checker is None:
        try:
            return await asyncio.to_thread(
                vision_fallback.quota_check, stage, task_id, run_id)
        except Exception:
            return {"allowed": False, "reason": "QUOTA_CHECK_FAILED"}
    try:
        try:
            value = checker(stage=stage, task_id=task_id, run_id=run_id)
        except TypeError:
            try:
                value = checker(stage)
            except TypeError:
                value = checker()
        value = await _maybe_await(value)
    except Exception:
        return {"allowed": False, "reason": "QUOTA_CHECK_FAILED"}
    return value if isinstance(value, dict) else {"allowed": False, "reason": "QUOTA_CHECK_FAILED"}


async def run_ladder(
    *,
    action: Any,
    intent: Any = "",
    site_name: Any = "",
    selector: Any = "",
    data: Optional[Dict[str, Any]] = None,
    profile_dir: Optional[Any] = None,
    task_id: str = "",
    run_id: str = "",
    read_dom: Optional[Callable[[], Any]] = None,
    selector_exists: Optional[Callable[[str], Any]] = None,
    perform_selector: Optional[Callable[[str, str, Dict[str, Any]], Any]] = None,
    perform_click_xy: Optional[Callable[[float, float, Dict[str, Any]], Any]] = None,
    capture_screenshot: Optional[Callable[[], Any]] = None,
    text_transport: Optional[Callable[[Dict[str, Any]], Any]] = None,
    vision_transport: Optional[Callable[[Dict[str, Any]], Any]] = None,
    quota_checker: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    payload = dict(data or {})
    act = str(action or "").strip().lower()
    intent_text = " ".join(str(intent or "").replace("\r", " ").replace("\n", " ").split())[:240]
    site = site_guidance.sanitize_site_name(site_name or payload.get("site_name") or "default")
    res = _base_result(site, act, intent_text)
    steps: List[Dict[str, Any]] = res["steps"]

    if act not in LADDER_ACTIONS:
        return _finish_failure(res, 0, "INVALID_LADDER_ACTION", "unsupported ladder action")

    guidance = site_guidance.load_guidance(site, profile_dir)

    # ------------------------------------------------------------------ Tier 1
    explicit_selector = vision_fallback.clean_selector(selector or payload.get("selector"))
    if act == "read_dom":
        res["tier_attempted"] = 1
        try:
            text = await _maybe_await(read_dom()) if read_dom else ""
        except Exception as exc:
            steps.append({"tier": 1, "ok": False, "reason": "cdp_unavailable"})
            return _finish_failure(res, 1, "cdp_unavailable", str(exc)[:120])
        if text is None:
            steps.append({"tier": 1, "ok": False, "reason": "cdp_unavailable"})
            return _finish_failure(res, 1, "cdp_unavailable", "dom unavailable")
        text = str(text)
        steps.append({"tier": 1, "ok": True, "reason": "dom_direct"})
        res.update({
            "ok": True, "tier": 1, "tier1_hit": True, "ladder_failure": False,
            "exec": {"text": text, "chars": len(text),
                     "bytes": len(text.encode("utf-8"))},
        })
        return res

    if act == "screenshot":
        res["tier_attempted"] = 1
        try:
            shot = await _maybe_await(capture_screenshot()) if capture_screenshot else ""
        except Exception as exc:
            steps.append({"tier": 1, "ok": False, "reason": "cdp_unavailable"})
            return _finish_failure(res, 1, "cdp_unavailable", str(exc)[:120])
        if not shot:
            steps.append({"tier": 1, "ok": False, "reason": "screenshot_unavailable"})
            return _finish_failure(res, 1, "screenshot_unavailable", "empty screenshot")
        try:
            raw_len = len(base64.b64decode(str(shot)))
        except Exception:
            raw_len = len(str(shot))
        steps.append({"tier": 1, "ok": True, "reason": "screenshot_direct"})
        res.update({
            "ok": True, "tier": 1, "tier1_hit": True, "ladder_failure": False,
            "exec": {"image_base64": str(shot), "mime_type": "image/png",
                     "bytes": raw_len},
        })
        return res

    candidates: List[str] = []
    if explicit_selector:
        candidates.append(explicit_selector)
    for sel in site_guidance.candidates_for_action(guidance, act, intent_text):
        if sel and sel not in candidates:
            candidates.append(sel)
    if len(candidates) > 12:
        candidates = candidates[:12]

    res["tier_attempted"] = 1
    tier1_reason = "tier1_miss"
    for sel in candidates:
        if selector_exists is not None:
            try:
                exists = bool(await _maybe_await(selector_exists(sel)))
            except Exception as exc:
                steps.append({"tier": 1, "ok": False, "reason": "cdp_unavailable"})
                return _finish_failure(res, 1, "cdp_unavailable", str(exc)[:120])
            if not exists:
                continue
        if perform_selector is None:
            continue
        try:
            exec_res = await _maybe_await(perform_selector(act, sel, payload))
        except Exception as exc:
            steps.append({"tier": 1, "ok": False, "reason": "cdp_unavailable"})
            return _finish_failure(res, 1, "cdp_unavailable", str(exc)[:120])
        error = _hook_error(exec_res)
        if _hook_result_ok(exec_res):
            steps.append({"tier": 1, "ok": True, "reason": "guidance_selector"})
            res.update({
                "ok": True, "tier": 1, "tier1_hit": True, "ladder_failure": False,
                "selector": sel,
                "exec": exec_res if isinstance(exec_res, dict) else {},
            })
            return res
        if error == "cdp_unavailable":
            steps.append({"tier": 1, "ok": False, "reason": "cdp_unavailable"})
            return _finish_failure(res, 1, "cdp_unavailable", "cdp unavailable")
        if error and error != "selector_not_found":
            tier1_reason = error
        continue

    if act == "click" and perform_click_xy is not None:
        xy = _clean_xy(payload)
        if xy is not None:
            try:
                exec_res = await _maybe_await(perform_click_xy(xy[0], xy[1], payload))
            except Exception as exc:
                steps.append({"tier": 1, "ok": False, "reason": "cdp_unavailable"})
                return _finish_failure(res, 1, "cdp_unavailable", str(exc)[:120])
            if _hook_result_ok(exec_res):
                steps.append({"tier": 1, "ok": True, "reason": "xy_direct"})
                res.update({
                    "ok": True, "tier": 1, "tier1_hit": True, "ladder_failure": False,
                    "exec": exec_res if isinstance(exec_res, dict) else {},
                })
                return res
            if _hook_error(exec_res) == "cdp_unavailable":
                steps.append({"tier": 1, "ok": False, "reason": "cdp_unavailable"})
                return _finish_failure(res, 1, "cdp_unavailable", "cdp unavailable")

    steps.append({"tier": 1, "ok": False, "reason": tier1_reason})

    # ------------------------------------------------------------------ Tier 2
    dom_text = ""
    if act in SELECTOR_ACTIONS:
        res["tier_attempted"] = 2
        try:
            dom_raw = await _maybe_await(read_dom()) if read_dom else ""
        except Exception as exc:
            steps.append({"tier": 2, "ok": False, "reason": "dom_unavailable"})
            # CDP is down: skip Tier-3 too (no useful screenshot, no quota burn).
            if "cdp" in str(exc).lower() or "unavailable" in str(exc).lower():
                return _finish_failure(res, 2, "cdp_unavailable", str(exc)[:120])
            dom_raw = ""
        dom_text = str(dom_raw or "")[:24000]
        if dom_text.strip():
            t2 = await asyncio.to_thread(
                vision_fallback.tier2_identify,
                dom_text, intent_text, act, text_transport, site, None,
            )
        else:
            t2 = {"ok": False, "tier": 2, "reason": "dom_empty",
                  "model": vision_fallback.fast_model()}
        res["tier2_model"] = str(t2.get("model") or vision_fallback.fast_model())
        if t2.get("ok"):
            sel = vision_fallback.clean_selector(t2.get("selector"))
            exists = True
            if sel and selector_exists is not None:
                try:
                    exists = bool(await _maybe_await(selector_exists(sel)))
                except Exception as exc:
                    steps.append({"tier": 2, "ok": False, "reason": "cdp_unavailable"})
                    return _finish_failure(res, 2, "cdp_unavailable", str(exc)[:120])
            if sel and exists and perform_selector is not None:
                try:
                    exec_res = await _maybe_await(perform_selector(act, sel, payload))
                except Exception as exc:
                    steps.append({"tier": 2, "ok": False, "reason": "cdp_unavailable"})
                    return _finish_failure(res, 2, "cdp_unavailable", str(exc)[:120])
                if _hook_result_ok(exec_res):
                    learn = site_guidance.record_fallback(
                        site, act, intent_text, 2, selector=sel,
                        failure_reason=tier1_reason, profile_dir_arg=profile_dir,
                        success=True)
                    steps.append({"tier": 2, "ok": True, "reason": "text_model"})
                    res.update({
                        "ok": True, "tier": 2, "tier2_hit": True,
                        "ladder_failure": False, "selector": sel,
                        "exec": exec_res if isinstance(exec_res, dict) else {},
                        "guidance_updated": bool(learn.get("updated")),
                        "guidance_updates": [learn["label"]] if learn.get("updated") and learn.get("label") else [],
                    })
                    return res
                if _hook_error(exec_res) == "cdp_unavailable":
                    steps.append({"tier": 2, "ok": False, "reason": "cdp_unavailable"})
                    return _finish_failure(res, 2, "cdp_unavailable", "cdp unavailable")
            t2 = {"ok": False, "tier": 2, "reason": "selector_not_found",
                  "model": t2.get("model")}
        steps.append({"tier": 2, "ok": False, "reason": str(t2.get("reason") or "tier2_failed")[:120]})

    # ------------------------------------------------------------------ Tier 3
    res["tier_attempted"] = 3
    if act not in SELECTOR_ACTIONS:
        return _finish_failure(res, 2, "ladder_failed", "no fallback tier for action")

    qinfo = await _call_quota_checker(quota_checker, task_id, run_id)
    if qinfo.get("allowed") is not True:
        code = "VISION_QUOTA_EXHAUSTED"
        reason = str(qinfo.get("reason") or "STRONG_QUOTA_EXCEEDED")[:120]
        res["quota_denied"] = True
        res["quota_check"] = {
            "allowed": False, "reason": reason,
            "strong_calls": int(qinfo.get("strong_calls") or 0),
            "cap": int(qinfo.get("cap") or 0),
        }
        steps.append({"tier": 3, "ok": False, "reason": code})
        return _finish_failure(res, 3, code, reason)

    try:
        shot = await _maybe_await(capture_screenshot()) if capture_screenshot else ""
    except Exception as exc:
        steps.append({"tier": 3, "ok": False, "reason": "cdp_unavailable"})
        return _finish_failure(res, 3, "cdp_unavailable", str(exc)[:120])
    if not shot:
        steps.append({"tier": 3, "ok": False, "reason": "screenshot_unavailable"})
        return _finish_failure(res, 3, "screenshot_unavailable", "empty screenshot")

    v3 = await asyncio.to_thread(
        vision_fallback.vision_identify,
        shot, intent_text, act, task_id, run_id, site,
        vision_fallback.VISION_STAGE, vision_transport, quota_checker, True, None,
    )
    res["vision"] = {
        k: v3.get(k) for k in ("element_description", "approx_location",
                               "action", "confidence", "model")
        if v3.get(k) is not None
    }
    if not v3.get("ok"):
        code = str(v3.get("code") or "VISION_FAILED")
        reason = str(v3.get("reason") or code)
        if code == "VISION_QUOTA_EXHAUSTED":
            res["quota_denied"] = True
            steps.append({"tier": 3, "ok": False, "reason": code})
            return _finish_failure(res, 3, code, reason)
        learn = site_guidance.record_fallback(
            site, act, intent_text, 3, selector="", failure_reason=code,
            profile_dir_arg=profile_dir, success=False)
        res["guidance_updated"] = bool(learn.get("updated"))
        res["guidance_updates"] = [learn["label"]] if learn.get("updated") and learn.get("label") else []
        steps.append({"tier": 3, "ok": False, "reason": code})
        return _finish_failure(res, 3, code, reason)

    # Execute the vision result: selector first, then normalized x/y click.
    v_selector = vision_fallback.clean_selector(v3.get("selector"))
    exec_res = None
    exec_error = ""
    if v_selector and perform_selector is not None:
        exists = True
        if selector_exists is not None:
            try:
                exists = bool(await _maybe_await(selector_exists(v_selector)))
            except Exception as exc:
                steps.append({"tier": 3, "ok": False, "reason": "cdp_unavailable"})
                return _finish_failure(res, 3, "cdp_unavailable", str(exc)[:120])
        if exists:
            try:
                exec_res = await _maybe_await(perform_selector(act, v_selector, payload))
            except Exception as exc:
                steps.append({"tier": 3, "ok": False, "reason": "cdp_unavailable"})
                return _finish_failure(res, 3, "cdp_unavailable", str(exc)[:120])
            if _hook_result_ok(exec_res):
                learn = site_guidance.record_fallback(
                    site, act, intent_text, 3, selector=v_selector,
                    failure_reason="tier1_tier2_miss", profile_dir_arg=profile_dir,
                    success=True)
                steps.append({"tier": 3, "ok": True, "reason": "vision_selector"})
                res.update({
                    "ok": True, "tier": 3, "tier3_hit": True,
                    "ladder_failure": False, "selector": v_selector,
                    "exec": exec_res if isinstance(exec_res, dict) else {},
                    "guidance_updated": bool(learn.get("updated")),
                    "guidance_updates": [learn["label"]] if learn.get("updated") and learn.get("label") else [],
                })
                return res
            exec_error = _hook_error(exec_res)
    if act == "click" and perform_click_xy is not None and "x" in v3 and "y" in v3:
        try:
            exec_res = await _maybe_await(perform_click_xy(float(v3["x"]), float(v3["y"]), payload))
        except Exception as exc:
            steps.append({"tier": 3, "ok": False, "reason": "cdp_unavailable"})
            return _finish_failure(res, 3, "cdp_unavailable", str(exc)[:120])
        if _hook_result_ok(exec_res):
            learn = site_guidance.record_fallback(
                site, act, intent_text, 3, selector="",
                failure_reason="tier1_tier2_miss", profile_dir_arg=profile_dir,
                success=False)
            steps.append({"tier": 3, "ok": True, "reason": "vision_xy"})
            res.update({
                "ok": True, "tier": 3, "tier3_hit": True,
                "ladder_failure": False,
                "exec": exec_res if isinstance(exec_res, dict) else {},
                "guidance_updated": bool(learn.get("updated")),
                "guidance_updates": [learn["label"]] if learn.get("updated") and learn.get("label") else [],
            })
            return res
        exec_error = _hook_error(exec_res) or exec_error

    learn = site_guidance.record_fallback(
        site, act, intent_text, 3, selector=v_selector,
        failure_reason=exec_error or "vision_exec_failed", profile_dir_arg=profile_dir,
        success=False)
    res["guidance_updated"] = bool(learn.get("updated"))
    res["guidance_updates"] = [learn["label"]] if learn.get("updated") and learn.get("label") else []
    steps.append({"tier": 3, "ok": False, "reason": exec_error or "vision_exec_failed"})
    return _finish_failure(res, 3, "LADDER_EXEC_FAILED", exec_error or "vision action failed")
