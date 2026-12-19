#!/usr/bin/env python3
"""Deterministic mocked tests for Step 4 (3-tier action execution ladder).

No live Browser, CDP, network or LLM calls are made. All model transports,
screenshots and the Brain QUOTA_CHECK callback are local fakes.
"""

import asyncio
import base64
import json
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import control_plane  # noqa: E402
import cp_ladder  # noqa: E402
import site_guidance  # noqa: E402
import vision_fallback  # noqa: E402


def _test_profile():
    tmp = Path(tempfile.mkdtemp(prefix="step4_profile_"))
    saved = os.environ.get("SITE_GUIDANCE_DIR")
    os.environ.pop("SITE_GUIDANCE_DIR", None)
    return tmp, saved


def _restore_profile(tmp, saved):
    if saved is None:
        os.environ.pop("SITE_GUIDANCE_DIR", None)
    else:
        os.environ["SITE_GUIDANCE_DIR"] = saved
    shutil.rmtree(tmp, ignore_errors=True)


def _fail_hook(name):
    def hook(*_args, **_kwargs):
        raise AssertionError("%s must not be called on this path" % name)
    return hook


def _async_fail_hook(name):
    async def hook(*_args, **_kwargs):
        raise AssertionError("%s must not be called on this path" % name)
    return hook


# ---------------------------------------------------------------------------
# Proof 1: Tier-1 guidance/DOM hit is zero-cost (no model, no quota, no DOM)
# ---------------------------------------------------------------------------
def test_tier1_hit_zero_cost():
    tmp, saved = _test_profile()
    try:
        site = "tier1.test"
        site_guidance.save_guidance(site, {
            "selectors": {"generate_button": "#go"},
            "action_selectors": {"click": ["#go"]},
        }, tmp)
        calls = []

        async def selector_exists(sel):
            calls.append(("exists", sel))
            return sel == "#go"

        async def perform_selector(act, sel, payload):
            calls.append(("perform", act, sel))
            return {"ok": True, "status": "ok", "action": act, "selector": sel}

        res = asyncio.run(cp_ladder.run_ladder(
            action="click", intent="click generate", site_name=site,
            profile_dir=tmp,
            read_dom=_async_fail_hook("read_dom"),
            selector_exists=selector_exists,
            perform_selector=perform_selector,
            perform_click_xy=_async_fail_hook("click_xy"),
            capture_screenshot=_async_fail_hook("capture_screenshot"),
            text_transport=_fail_hook("tier2_transport"),
            vision_transport=_fail_hook("tier3_transport"),
            quota_checker=_async_fail_hook("quota_checker"),
        ))
        assert res["ok"] is True and res["tier"] == 1, res
        assert res["tier1_hit"] is True and res["tier2_hit"] is False, res
        assert res["tier3_hit"] is False and res["ladder_failure"] is False, res
        assert res["selector"] == "#go", res
        assert res["guidance_updated"] is False and res["guidance_updates"] == [], res
        assert res["exec"].get("status") == "ok", res
        assert ("perform", "click", "#go") in calls, calls
        assert all(c[0] in ("exists", "perform") for c in calls), calls
    finally:
        _restore_profile(tmp, saved)


# ---------------------------------------------------------------------------
# Proof 2: Tier-1 miss -> Tier-2 DOM-text FAST_MODEL success + guidance update
# ---------------------------------------------------------------------------
def test_tier2_dom_text_success_and_guidance_learning():
    tmp, saved = _test_profile()
    try:
        site = "tier2.test"
        text_calls = []

        def text_transport(payload):
            text_calls.append(payload)
            return {"selector": "#learned-btn", "confidence": "high"}

        async def selector_exists(sel):
            return sel == "#learned-btn"

        async def perform_selector(act, sel, payload):
            if sel != "#learned-btn":
                return {"ok": False, "error": "selector_not_found"}
            return {"ok": True, "status": "ok", "action": act, "selector": sel}

        async def read_dom():
            return "button.new-create Generate image"

        res = asyncio.run(cp_ladder.run_ladder(
            action="click", intent="Generate image", site_name=site,
            profile_dir=tmp,
            read_dom=read_dom,
            selector_exists=selector_exists,
            perform_selector=perform_selector,
            perform_click_xy=_async_fail_hook("click_xy"),
            capture_screenshot=_async_fail_hook("capture_screenshot"),
            text_transport=text_transport,
            vision_transport=_fail_hook("tier3_transport"),
            quota_checker=_async_fail_hook("quota_checker"),
        ))
        assert res["ok"] is True and res["tier"] == 2, res
        assert res["tier1_hit"] is False and res["tier2_hit"] is True, res
        assert res["tier3_hit"] is False and res["ladder_failure"] is False, res
        assert res["selector"] == "#learned-btn", res
        assert res["guidance_updated"] is True, res
        assert res["guidance_updates"] == [site + "/click"], res
        assert len(text_calls) == 1, text_calls
        payload = text_calls[0]
        assert payload["kind"] == "browser_tier2_text", payload
        assert payload["model"] == vision_fallback.fast_model(), payload
        assert "gemini-3.8" not in payload["model"], payload
        assert "screenshot_b64" not in payload, payload
        assert payload["dom_text"] == "button.new-create Generate image", payload
        assert res["tier2_model"] == vision_fallback.fast_model(), res

        path = site_guidance.guidance_path(site, tmp)
        assert path.is_file(), path
        mode = stat.S_IMODE(os.stat(path).st_mode)
        assert mode == 0o600, oct(mode)
        stored = json.loads(path.read_text(encoding="utf-8"))
        assert stored["action_selectors"]["click"][0] == "#learned-btn", stored
        assert stored["selectors"]["generate_button"] == "#learned-btn", stored
        assert stored["stats"]["tier2_hits"] == 1, stored
        assert stored["stats"]["updates"] >= 1, stored
        assert any("tier2 learned click" in p for p in stored["known_failure_patterns"]), stored

        # The learned selector is used by Tier 1 on the next identical action.
        res2 = asyncio.run(cp_ladder.run_ladder(
            action="click", intent="Generate image", site_name=site,
            profile_dir=tmp,
            read_dom=_async_fail_hook("read_dom_on_tier1_hit"),
            selector_exists=selector_exists,
            perform_selector=perform_selector,
            perform_click_xy=_async_fail_hook("click_xy"),
            capture_screenshot=_async_fail_hook("capture_screenshot"),
            text_transport=_fail_hook("tier2_transport_on_tier1_hit"),
            vision_transport=_fail_hook("tier3_transport_on_tier1_hit"),
            quota_checker=_async_fail_hook("quota_checker_on_tier1_hit"),
        ))
        assert res2["ok"] is True and res2["tier"] == 1, res2
        assert res2["selector"] == "#learned-btn", res2
    finally:
        _restore_profile(tmp, saved)


# ---------------------------------------------------------------------------
# Proof 3: Tier-1+2 fail -> Tier-3 QUOTA_CHECK denied -> zero model calls
# ---------------------------------------------------------------------------
def test_tier3_quota_denied_no_model_call():
    tmp, saved = _test_profile()
    try:
        site = "tier3deny.test"
        quota_calls = []
        capture_calls = []
        t2_calls = []

        def text_transport(payload):
            t2_calls.append(payload)
            return {"ok": False, "error": "no_selector"}

        async def quota_checker(**kwargs):
            quota_calls.append(kwargs)
            return {"allowed": False, "reason": "STRONG_QUOTA_EXCEEDED",
                    "strong_calls": 3, "cap": 3}

        async def capture_screenshot():
            capture_calls.append(True)
            return base64.b64encode(b"fake-png").decode()

        async def read_dom():
            return "div.page no useful buttons"

        async def selector_exists(_sel):
            return False

        async def perform_selector(act, sel, payload):
            return {"ok": False, "error": "selector_not_found"}

        res = asyncio.run(cp_ladder.run_ladder(
            action="click", intent="download result", site_name=site,
            task_id="STEP4TASK", run_id="run-step4-1", profile_dir=tmp,
            read_dom=read_dom,
            selector_exists=selector_exists,
            perform_selector=perform_selector,
            perform_click_xy=_async_fail_hook("click_xy"),
            capture_screenshot=capture_screenshot,
            text_transport=text_transport,
            vision_transport=_fail_hook("tier3_transport"),
            quota_checker=quota_checker,
        ))
        assert res["ok"] is False, res
        assert res["code"] == "VISION_QUOTA_EXHAUSTED", res
        assert res["error"] == "VISION_QUOTA_EXHAUSTED", res
        assert res["quota_denied"] is True, res
        assert res["tier"] == 3 and res["tier_attempted"] == 3, res
        assert res["ladder_failure"] is True, res
        assert res["tier3_hit"] is False, res
        assert res["quota_check"]["allowed"] is False, res
        assert res["quota_check"]["cap"] == 3, res
        assert len(quota_calls) == 1, quota_calls
        assert quota_calls[0]["stage"] == "browser_vision_tier3", quota_calls
        assert capture_calls == [], "screenshot must not be captured when denied"
        assert len(t2_calls) == 1 and t2_calls[0]["model"] == vision_fallback.fast_model(), t2_calls
        # A denied Tier-3 attempt must not poison guidance with a learned selector.
        stored = site_guidance.load_guidance(site, tmp)
        assert stored["action_selectors"]["click"] == [], stored

        # Direct vision contract also refuses before calling the model transport.
        direct = vision_fallback.vision_identify(
            "ZmFrZQ==", "download result", "click", site_name=site,
            quota_checker=lambda **_kw: {"allowed": False, "reason": "STRONG_QUOTA_EXCEEDED"},
            transport=_fail_hook("direct_vision_transport"),
        )
        assert direct["ok"] is False and direct["code"] == "VISION_QUOTA_EXHAUSTED", direct
        assert direct["quota_denied"] is True, direct

        # quota_check() parses the callback.sh CALLBACK_JSON contract and fails closed.
        fake_cb = tmp / "fake_callback.sh"
        fake_cb.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = \"post\" ]; then\n"
            "  printf '%s\\n' 'CALLBACK_JSON={\"status\":\"success\",\"event\":\"QUOTA_CHECK\",\"allowed\":false,\"reason\":\"STRONG_QUOTA_EXCEEDED\",\"strong_calls\":3,\"cap\":3}'\n"
            "  echo CALLBACK_POST_OK\n"
            "fi\n",
            encoding="utf-8",
        )
        os.chmod(fake_cb, 0o700)
        q = vision_fallback.quota_check(callback=str(fake_cb))
        assert q["allowed"] is False and q["reason"] == "STRONG_QUOTA_EXCEEDED", q
        assert q["strong_calls"] == 3 and q["cap"] == 3, q
        assert q["stage"] == "browser_vision_tier3", q
    finally:
        _restore_profile(tmp, saved)


# ---------------------------------------------------------------------------
# Proof 4: Tier-1+2 fail -> Tier-3 allowed -> vision success + learned selector
# ---------------------------------------------------------------------------
def test_tier3_allowed_vision_success():
    tmp, saved = _test_profile()
    try:
        site = "tier3ok.test"
        events = []
        screenshot_b64 = base64.b64encode(b"fake-png-bytes").decode()

        def text_transport(payload):
            events.append(("tier2_model", payload.get("model")))
            return {"ok": False, "error": "no_selector"}

        async def read_dom():
            return "canvas app shell with icon-only controls"

        async def selector_exists(sel):
            return sel == "#vision-target"

        async def perform_selector(act, sel, payload):
            events.append(("perform", act, sel))
            if sel == "#vision-target":
                return {"ok": True, "status": "ok", "action": act, "selector": sel}
            return {"ok": False, "error": "selector_not_found"}

        async def quota_checker(**kwargs):
            events.append(("quota", kwargs.get("stage")))
            return {"allowed": True, "strong_calls": 1, "cap": 3}

        async def capture_screenshot():
            events.append(("screenshot", None))
            return screenshot_b64

        vision_calls = []

        def vision_transport(payload):
            vision_calls.append(payload)
            events.append(("vision_model", payload.get("model")))
            return {
                "element_description": "purple Generate button top right",
                "approx_location": "top-right",
                "action": "click",
                "confidence": "high",
                "selector": "#vision-target",
            }

        res = asyncio.run(cp_ladder.run_ladder(
            action="click", intent="click generate", site_name=site,
            task_id="STEP4TASK", run_id="run-step4-1", profile_dir=tmp,
            read_dom=read_dom,
            selector_exists=selector_exists,
            perform_selector=perform_selector,
            perform_click_xy=_async_fail_hook("click_xy"),
            capture_screenshot=capture_screenshot,
            text_transport=text_transport,
            vision_transport=vision_transport,
            quota_checker=quota_checker,
        ))
        assert res["ok"] is True and res["tier"] == 3, res
        assert res["tier3_hit"] is True and res["ladder_failure"] is False, res
        assert res["tier1_hit"] is False and res["tier2_hit"] is False, res
        assert res["selector"] == "#vision-target", res
        assert res["guidance_updated"] is True, res
        assert res["guidance_updates"] == [site + "/click"], res
        assert res["vision"]["confidence"] == "high", res
        assert len(vision_calls) == 1, vision_calls
        vpayload = vision_calls[0]
        assert vpayload["kind"] == "browser_vision_tier3", vpayload
        assert vpayload["stage"] == "browser_vision_tier3", vpayload
        assert vpayload["model"] == vision_fallback.vision_model(), vpayload
        assert vpayload["screenshot_b64"] == screenshot_b64, vpayload
        assert "Vision Fallback" in vpayload.get("system_prompt", ""), vpayload
        # Order: Tier 2 fast model -> quota check -> screenshot -> vision model -> action.
        kinds = [e[0] for e in events]
        assert kinds.index("tier2_model") < kinds.index("quota"), kinds
        assert kinds.index("quota") < kinds.index("screenshot") < kinds.index("vision_model"), kinds
        assert kinds.index("vision_model") < kinds.index("perform"), kinds

        stored = site_guidance.load_guidance(site, tmp)
        assert stored["action_selectors"]["click"][0] == "#vision-target", stored
        assert stored["stats"]["tier3_hits"] == 1, stored
        assert stored["stats"]["updates"] == 1, stored
    finally:
        _restore_profile(tmp, saved)


# ---------------------------------------------------------------------------
# Proof 5: CP_PAUSED + domain policy gates precede ladder; counters/summary/static
# ---------------------------------------------------------------------------
def _write_session(path, *, paused=False, allowed=None):
    path.write_text(json.dumps({
        "task_id": "STEP4TASK",
        "run_id": "run-step4-1",
        "profile_name": "work",
        "session_mode": "autonomous",
        "allowed_domains": allowed or [],
        "paused": bool(paused),
        **({"pause_reason": "captcha", "paused_by": "human"} if paused else {}),
        "ttl_sec": 20400,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }), encoding="utf-8")
    os.chmod(path, 0o600)


def test_gates_counters_summary_and_static_contracts():
    tmp = Path(tempfile.mkdtemp(prefix="step4_gate_"))
    saved_env = {k: os.environ.get(k) for k in (
        "SITE_GUIDANCE_DIR", "CP_TAKEOVER_FLAG_FILE", "CP_TAKEOVER_DONE_FILE",
        "BROWSER_PROFILE_DIR", "APPS_SCRIPT_URL", "APPS_SCRIPT_TOKEN")}
    os.environ.pop("SITE_GUIDANCE_DIR", None)
    os.environ.pop("APPS_SCRIPT_URL", None)
    os.environ.pop("APPS_SCRIPT_TOKEN", None)
    os.environ["CP_TAKEOVER_FLAG_FILE"] = str(tmp / "takeover.flag")
    os.environ["CP_TAKEOVER_DONE_FILE"] = str(tmp / "takeover.done")
    os.environ["BROWSER_PROFILE_DIR"] = str(tmp / "profile")
    orig_run_ladder = cp_ladder.run_ladder
    try:
        token_file = tmp / "cp.token"
        token_file.write_text("cp-step4-token-0123456789abcdef\n", encoding="utf-8")
        os.chmod(token_file, 0o600)
        session_file = tmp / "cp_session.json"
        policy_dir = tmp / "policy"
        audit_base = tmp / "audits"
        audit_base.mkdir()

        _write_session(session_file, paused=True)
        state = control_plane.ControlState(
            token_file=str(token_file), session_file=str(session_file),
            policy_dir=str(policy_dir), audit_base=str(audit_base),
            cdp_url="http://127.0.0.1:1")

        async def forbidden_ladder(**_kwargs):
            raise AssertionError("ladder must not run while paused")

        cp_ladder.run_ladder = forbidden_ladder
        status, body = asyncio.run(control_plane._perform_action(state, {
            "action": "click", "selector": "#go", "ladder": True,
            "intent": "click generate",
        }))
        assert status == 423 and body["code"] == "CP_PAUSED", (status, body)
        assert body["paused"] is True and body["pause_reason"] == "captcha", body
        assert state.audit_entries()[-1]["event"] == "CP_PAUSED", state.audit_entries()

        # Domain policy gate: unvisited domain -> HARD_PAUSE and zero ladder calls.
        session_file2 = tmp / "cp_session2.json"
        _write_session(session_file2, paused=False, allowed=[])
        state2 = control_plane.ControlState(
            token_file=str(token_file), session_file=str(session_file2),
            policy_dir=str(tmp / "policy2"), audit_base=str(tmp / "audits2"),
            cdp_url="http://127.0.0.1:1")
        cp_ladder.run_ladder = forbidden_ladder
        status, body = asyncio.run(control_plane._perform_action(state2, {
            "action": "click", "selector": "#go", "ladder": True,
            "intent": "click generate", "url": "https://evil.example/page",
        }))
        assert status == 409 and body["code"] == "UNVISITED_DOMAIN", (status, body)
        assert body["decision"] == "HARD_PAUSE", body
        assert state2.session.get("paused") is True, state2.session
        last = state2.audit_entries()[-1]
        assert last.get("event") == "POLICY_PAUSE" and last.get("decision") == "HARD_PAUSE", last
        assert control_plane.ladder_metrics(state2.audit_entries())["ladder_failures"] == 0

        # Allowed domain: ladder executes after the policy gate and records counters.
        session_file3 = tmp / "cp_session3.json"
        _write_session(session_file3, paused=False, allowed=["allowed.example"])
        state3 = control_plane.ControlState(
            token_file=str(token_file), session_file=str(session_file3),
            policy_dir=str(tmp / "policy3"), audit_base=str(tmp / "audits3"),
            cdp_url="http://127.0.0.1:1")
        ladder_calls = []

        async def fake_ladder(**kwargs):
            ladder_calls.append(kwargs)
            return {
                "ok": True, "tier": 2, "tier_attempted": 2,
                "tier1_hit": False, "tier2_hit": True, "tier3_hit": False,
                "ladder_failure": False, "selector": "#learned",
                "exec": {"ok": True, "status": "ok", "action": "click"},
                "guidance_updated": True, "guidance_updates": ["allowed.example/click"],
                "steps": [{"tier": 1, "ok": False}, {"tier": 2, "ok": True}],
                "site_name": "allowed.example", "action": "click",
            }

        cp_ladder.run_ladder = fake_ladder
        status, body = asyncio.run(control_plane._perform_action(state3, {
            "action": "click", "selector": "#go", "ladder": True,
            "intent": "click generate", "url": "https://allowed.example/app",
        }))
        assert status == 200 and body["ok"] is True, (status, body)
        assert body["tier"] == 2 and body["tier2_hit"] is True, body
        assert body["guidance_updated"] is True, body
        assert len(ladder_calls) == 1, ladder_calls
        assert ladder_calls[0]["profile_dir"] == str(state3.profile_dir), ladder_calls

        directory = state3.audit_dir
        summary = control_plane.build_summary(directory)
        assert summary["tier1_hits"] == 0, summary
        assert summary["tier2_hits"] == 1, summary
        assert summary["tier3_hits"] == 0, summary
        assert summary["ladder_failures"] == 0, summary
        assert summary["guidance_updates"] == ["allowed.example/click"], summary
        assert "tier1=0 tier2=1 tier3=0 ladder_failures=0 guidance=1" in summary["summary"], summary
        out_tar = tmp / "STEP4TASK_browser_audit.tar.gz"
        packed = control_plane.pack_audit(out_tar=str(out_tar), audit_dir=str(directory))
        assert packed["tier2_hits"] == 1 and packed["guidance_updates"] == ["allowed.example/click"], packed
        assert out_tar.is_file() and out_tar.stat().st_size > 0, out_tar
    finally:
        cp_ladder.run_ladder = orig_run_ladder
        for key, val in saved_env.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        shutil.rmtree(tmp, ignore_errors=True)

    # Static contracts across factory files.
    for name in ("site_guidance.py", "vision_fallback.py", "cp_ladder.py"):
        assert (HERE / name).is_file(), name
    sites_dir = ROOT / ".opencode" / "skills" / "browser-agent" / "context" / "sites"
    for name in ("_template.json", "generic.json", "README.md"):
        assert (sites_dir / name).is_file(), name
    for name in ("_template.json", "generic.json"):
        data = json.loads((sites_dir / name).read_text(encoding="utf-8"))
        for key in ("schema_version", "selectors", "action_selectors",
                    "typical_flow", "known_failure_patterns", "stats"):
            assert key in data, (name, key)
    cp = (HERE / "control_plane.py").read_text(encoding="utf-8")
    for token in ("cp_ladder", "site_guidance", "/cp/screenshot", "LADDER_TIER",
                  "ladder_metrics", "guidance_updates", "CP_PAUSED",
                  "tier1_hits", "tier2_hits", "tier3_hits", "ladder_failures"):
        assert token in cp, token
    ui = (HERE / "chrome_ui.py").read_text(encoding="utf-8")
    for token in ("/cp_screenshot", "cp_proxy_get", "tier1_hits",
                  "tier2_hits", "tier3_hits", "ladder_failures", "guidance_updates"):
        assert token in ui, token
    cb = (HERE / "callback.sh").read_text(encoding="utf-8")
    for token in ("tier1_hits", "tier2_hits", "tier3_hits", "ladder_failures",
                  "guidance_updates", "ladder_tier", "guidance_updated", "recorded"):
        assert token in cb, token
    wf = (ROOT / ".github" / "workflows" / "browser-live.yml").read_text(encoding="utf-8")
    for token in ("tier1_hits", "tier2_hits", "tier3_hits", "ladder_failures",
                  "guidance_updates", "AUDIT_TIER1", "AUDIT_GUIDANCE_JSON"):
        assert token in wf, token
    vf = (HERE / "vision_fallback.py").read_text(encoding="utf-8")
    for token in ("browser_vision_tier3", "VISION_QUOTA_EXHAUSTED",
                  "QUOTA_CHECK", "FAST_MODEL", "opencode/deepseek-v4.1-flash-free"):
        assert token in vf, token
    ladder_src = (HERE / "cp_ladder.py").read_text(encoding="utf-8")
    for token in ("tier1_hit", "tier2_hit", "tier3_hit", "quota_denied",
                  "VISION_QUOTA_EXHAUSTED"):
        assert token in ladder_src, token


def main():
    tests = [
        ("tier1 hit zero-cost", test_tier1_hit_zero_cost),
        ("tier2 fast-model DOM fallback + guidance learning", test_tier2_dom_text_success_and_guidance_learning),
        ("tier3 quota denied -> no model call", test_tier3_quota_denied_no_model_call),
        ("tier3 allowed vision success", test_tier3_allowed_vision_success),
        ("gates + counters + summary + static contracts", test_gates_counters_summary_and_static_contracts),
    ]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS " + name)
        except Exception as exc:
            import traceback
            traceback.print_exc()
            failed += 1
            print("FAIL %s: %r" % (name, exc))
    print("\nRESULT pass=%d fail=%d" % (len(tests) - failed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
