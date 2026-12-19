#!/usr/bin/env python3
"""Deterministic mocked tests for Step 7 (7c Session Mode UI + 7d Co-Pilot
Propose & Approve + PROPOSAL -> DECISION -> ACTION audit lineage).

No live Browser, CDP, network, Drive, Brain or LLM calls are made. Every CDP
command is replaced by an in-process fake returning synthetic values.
"""

import asyncio
import base64
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import control_plane  # noqa: E402


def _write_session(path, *, mode="co-pilot", allowed=None, paused=False):
    session = {
        "task_id": "STEP7TASK",
        "run_id": "run-step7-1",
        "profile_name": "work",
        "session_mode": mode,
        "allowed_domains": list(allowed if allowed is not None else ["example.com"]),
        "paused": bool(paused),
        "ttl_sec": 20400,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if paused:
        session["pause_reason"] = "captcha"
        session["paused_by"] = "human"
    path.write_text(json.dumps(session), encoding="utf-8")
    os.chmod(path, 0o600)


def _make_state(tmp, tag, *, mode="co-pilot", allowed=None, paused=False):
    base = tmp / tag
    base.mkdir(parents=True, exist_ok=True)
    token = "cp-step7-token-0123456789abcdef"
    token_file = base / "cp.token"
    token_file.write_text(token + "\n", encoding="utf-8")
    os.chmod(token_file, 0o600)
    session_file = base / "cp_session.json"
    _write_session(session_file, mode=mode, allowed=allowed, paused=paused)
    audit_base = base / "audits"
    audit_base.mkdir()
    saved_env = {k: os.environ.get(k) for k in (
        "SITE_GUIDANCE_DIR", "CP_TAKEOVER_FLAG_FILE", "CP_TAKEOVER_DONE_FILE",
        "BROWSER_PROFILE_DIR", "APPS_SCRIPT_URL", "APPS_SCRIPT_TOKEN")}
    os.environ.pop("SITE_GUIDANCE_DIR", None)
    os.environ.pop("APPS_SCRIPT_URL", None)
    os.environ.pop("APPS_SCRIPT_TOKEN", None)
    os.environ["CP_TAKEOVER_FLAG_FILE"] = str(base / "takeover.flag")
    os.environ["CP_TAKEOVER_DONE_FILE"] = str(base / "takeover.done")
    os.environ["BROWSER_PROFILE_DIR"] = str(base / "profile")
    state = control_plane.ControlState(
        token_file=str(token_file), session_file=str(session_file),
        policy_dir=str(base / "policy"), audit_base=str(audit_base),
        cdp_url="http://127.0.0.1:1")
    return state, token, saved_env


def _restore_env(saved_env):
    for key, val in saved_env.items():
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val


def _fake_cdp(calls):
    """In-process CDP stub: rects, screenshots, DOM text and click success."""
    async def fake(cdp_url, method, params=None, timeout=15.0):
        params = params or {}
        expr = str(params.get("expression") or "")
        calls.append({"method": method, "expr": expr, "params": params})
        if method == "Page.captureScreenshot":
            return {"data": base64.b64encode(b"\x89PNG\r\n\x1a\nstep7-shot").decode()}
        if method == "Runtime.evaluate":
            if "getBoundingClientRect" in expr:
                return {"result": {"value": {"x": 12, "y": 24, "width": 40, "height": 20}}}
            if "innerText" in expr:
                return {"result": {"value": "checkout page text"}}
            return {"result": {"value": True}}
        return {}
    return fake


def _sensitive_submit():
    return {
        "action": "submit", "selector": "#place-order",
        "intent": "submit order", "url": "https://example.com/checkout",
    }


def _sensitive_delete():
    return {
        "action": "click", "selector": "#delete-account",
        "intent": "delete account", "url": "https://example.com/settings",
    }


# ---------------------------------------------------------------------------
# Proof 1: co-pilot routine actions auto-execute (zero proposals/card)
# ---------------------------------------------------------------------------
def test_copilot_routine_auto_executes():
    tmp = Path(tempfile.mkdtemp(prefix="step7_routine_"))
    saved_env = None
    orig_cdp = control_plane.cdp_command
    try:
        state, _token, saved_env = _make_state(tmp, "co-pilot", mode="co-pilot")
        calls = []
        control_plane.cdp_command = _fake_cdp(calls)
        status, body = asyncio.run(control_plane._perform_action(state, {
            "action": "click", "selector": "#generate", "intent": "click generate",
            "url": "https://example.com/app",
        }))
        assert status == 200 and body["ok"] is True and body["status"] == "ok", (status, body)
        assert body["action"] == "click" and body["decision"] == "ALLOW", body
        assert any("el.click()" in c["expr"] for c in calls), calls
        # read_dom is routine too.
        status, body = asyncio.run(control_plane._perform_action(state, {
            "action": "read_dom", "intent": "read the page"}))
        assert status == 200 and body["status"] == "ok" and "checkout page text" in body["text"], body
        entries = state.audit_entries()
        assert not any(e.get("event", "").startswith("PROPOSAL_") for e in entries), entries
        payload = state.proposal_payload()
        assert payload["proposal_pending"] is False and payload["proposal"] is None, payload
        assert payload["proposals_total"] == 0, payload
        assert payload["proposals_approved"] == 0 and payload["proposals_rejected"] == 0, payload
        summary = control_plane.build_summary(state.audit_dir)
        assert summary["proposals_total"] == 0 and summary["proposal_pending"] is False, summary
        assert "proposals=0 approved=0 rejected=0 proposal_pending=false" in summary["summary"], summary
    finally:
        control_plane.cdp_command = orig_cdp
        if saved_env is not None:
            _restore_env(saved_env)
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Proof 2: sensitive action emits PENDING proposal + highlight/screenshot and
#          holds without executing; HTTP /cp/proposal + screenshot proxy data
# ---------------------------------------------------------------------------
def test_copilot_sensitive_holds_pending_with_evidence():
    tmp = Path(tempfile.mkdtemp(prefix="step7_pending_"))
    saved_env = None
    orig_cdp = control_plane.cdp_command
    try:
        state, token, saved_env = _make_state(tmp, "co-pilot", mode="co-pilot")
        calls = []
        control_plane.cdp_command = _fake_cdp(calls)
        action = _sensitive_submit()
        status, body = asyncio.run(control_plane._perform_action(state, action))
        assert status == 202, (status, body)
        assert body["status"] == "pending" and body["decision"] == "PENDING", body
        assert body["code"] == "COPILOT_PROPOSAL_PENDING", body
        assert body["proposal_pending"] is True, body
        pid = body["proposal_id"]
        assert pid.startswith("prop_"), pid
        prop = body["proposal"]
        assert prop["proposal_id"] == pid and prop["status"] == "PENDING", prop
        assert prop["action"] == "submit" and prop["selector"] == "#place-order", prop
        assert prop["target"] == "#place-order" and prop["domain"] == "example.com", prop
        assert prop["reason"], prop
        assert prop["highlight"]["mode"] == "element", prop
        for key, expected in (("x", 12.0), ("y", 24.0), ("width", 40.0), ("height", 20.0)):
            assert float(prop["highlight"][key]) == expected, prop
        shot_rel = prop["screenshot_path"]
        assert shot_rel.startswith("shots/proposal_"), prop
        shot_file = state.audit_dir / shot_rel
        assert shot_file.is_file() and shot_file.read_bytes().startswith(b"\x89PNG"), shot_file
        assert b"step7-shot" in shot_file.read_bytes(), "fake CDP screenshot must be stored"
        # Held: the submit action itself never ran (only rect lookup + screenshot).
        assert any("getBoundingClientRect" in c["expr"] for c in calls), calls
        assert any(c["method"] == "Page.captureScreenshot" for c in calls), calls
        assert not any("requestSubmit" in c["expr"] for c in calls), calls

        # Re-issuing a sensitive action while one is pending holds the SAME proposal.
        status2, body2 = asyncio.run(control_plane._perform_action(state, action))
        assert status2 == 202 and body2["proposal_id"] == pid, (status2, body2)
        assert body2["proposal_pending"] is True, body2
        total_created = [e for e in state.audit_entries()
                         if e.get("event") == "PROPOSAL_CREATED"]
        assert len(total_created) == 1, total_created
        created = total_created[0]
        assert created["proposal_id"] == pid and created["decision"] == "PENDING", created
        assert created["highlight"]["x"] == 12.0 and created["screenshot_path"] == shot_rel, created
        assert "status" not in json.dumps(created), created

        # HTTP surface: auth enforced, metadata, screenshot bytes, decide route.
        from aiohttp.test_utils import TestServer, TestClient

        async def http_checks():
            server = TestServer(control_plane.make_app(state))
            client = TestClient(server)
            await client.start_server()
            try:
                r = await client.get("/cp/proposal")
                assert r.status == 401, r.status
                r = await client.get("/cp/proposal", headers={"x-artgen-cp-token": token})
                assert r.status == 200, r.status
                meta = await r.json()
                assert meta["proposal_pending"] is True and meta["proposal_id"] == pid, meta
                assert meta["session_mode"] == "co-pilot", meta
                r = await client.get("/cp/proposal/screenshot",
                                     headers={"x-artgen-cp-token": token})
                assert r.status == 200 and r.content_type == "image/png", (r.status, r.content_type)
                raw = await r.read()
                assert raw.startswith(b"\x89PNG") and b"step7-shot" in raw, raw[:40]
                r = await client.post("/cp/proposal/decide",
                                      headers={"x-artgen-cp-token": token},
                                      json={"proposal_id": pid, "decision": "reject",
                                            "note": "not now"})
                assert r.status == 200, r.status
                decided = await r.json()
                assert decided["status"] == "rejected" and decided["rejected"] is True, decided
                assert decided["code"] == "COPILOT_REJECTED", decided
                assert decided["proposals_rejected"] == 1, decided
                r = await client.get("/cp/proposal", headers={"x-artgen-cp-token": token})
                assert r.status == 200
                after = await r.json()
                assert after["proposal_pending"] is False and after["proposal"] is None, after
                assert after["proposals_rejected"] == 1, after
            finally:
                await client.close()

        asyncio.run(http_checks())
    finally:
        control_plane.cdp_command = orig_cdp
        if saved_env is not None:
            _restore_env(saved_env)
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Proof 3: approve executes the exact proposed action once and writes the full
#          PROPOSAL -> DECISION(approve) -> ACTION lineage + summary counters
# ---------------------------------------------------------------------------
def test_approve_executes_exact_action_and_audit_lineage():
    tmp = Path(tempfile.mkdtemp(prefix="step7_approve_"))
    saved_env = None
    orig_cdp = control_plane.cdp_command
    try:
        state, _token, saved_env = _make_state(tmp, "co-pilot", mode="co-pilot")
        calls = []
        control_plane.cdp_command = _fake_cdp(calls)
        action = _sensitive_submit()
        status, body = asyncio.run(control_plane._perform_action(state, action))
        assert status == 202 and body["proposal_pending"] is True, (status, body)
        pid = body["proposal_id"]
        before = len(calls)

        # Decision request tries to expand scope with different fields; the
        # stored proposal payload must be executed verbatim instead.
        decision = {
            "proposal_id": pid, "decision": "approve", "note": "ship it",
            "action": "navigate", "url": "https://evil.example/other",
            "selector": "#different", "intent": "go elsewhere",
        }
        status, result = asyncio.run(control_plane._handle_proposal_decide(state, decision))
        assert status == 200, (status, result)
        assert result["status"] == "ok" and result["proposal_approved"] is True, result
        assert result["proposal_executed"] is True and result["decision"] == "approve", result
        assert result["proposal_id"] == pid and result["proposal_pending"] is False, result
        assert result["proposals_total"] == 1 and result["proposals_approved"] == 1, result
        assert result["proposals_rejected"] == 0, result
        assert result["action"] == "submit", result
        new_calls = calls[before:]
        submit_calls = [c for c in new_calls if "requestSubmit" in c["expr"]]
        assert len(submit_calls) == 1, new_calls
        assert "#place-order" in submit_calls[0]["expr"], submit_calls
        assert "#different" not in submit_calls[0]["expr"], submit_calls
        assert not any("evil.example" in str(c["params"]) for c in new_calls), new_calls
        # Decision cannot be replayed now that no proposal is pending.
        status2, replay = asyncio.run(control_plane._handle_proposal_decide(state, decision))
        assert status2 == 404 and replay["code"] == "PROPOSAL_NOT_FOUND", (status2, replay)

        entries = state.audit_entries()
        events = [str(e.get("event") or "") for e in entries]
        idx_created = next(i for i, e in enumerate(entries)
                           if e.get("event") == "PROPOSAL_CREATED")
        idx_approved = next(i for i, e in enumerate(entries)
                            if e.get("event") == "PROPOSAL_APPROVED")
        idx_executed = next(i for i, e in enumerate(entries)
                            if e.get("event") == "PROPOSAL_EXECUTED")
        assert idx_created < idx_approved < idx_executed, events
        assert entries[idx_approved]["decision"] == "APPROVE", entries[idx_approved]
        assert entries[idx_approved]["code"] == "PROPOSAL_APPROVED", entries[idx_approved]
        action_rows = [e for e in entries
                       if e.get("proposal_id") == pid and e.get("action") == "submit"
                       and e.get("decision") == "ALLOW"]
        assert len(action_rows) == 1 and action_rows[0]["ok"] is True, action_rows
        assert entries[idx_executed]["ok"] is True, entries[idx_executed]
        assert entries[idx_executed]["proposal_id"] == pid, entries[idx_executed]

        payload = state.proposal_payload()
        assert payload["proposal_pending"] is False, payload
        assert payload["proposals_total"] == 1 and payload["proposals_approved"] == 1, payload
        assert payload["proposals_rejected"] == 0, payload
        summary = control_plane.build_summary(state.audit_dir)
        assert summary["proposals_total"] == 1, summary
        assert summary["proposals_approved"] == 1, summary
        assert summary["proposals_rejected"] == 0, summary
        assert summary["proposal_pending"] is False, summary
        assert "proposals=1 approved=1 rejected=0 proposal_pending=false" in summary["summary"], summary
        lineage = summary["proposal_lineage"]
        assert len(lineage) == 1, lineage
        row = lineage[0]
        assert row["proposal_id"] == pid and row["action"] == "submit", row
        assert row["decision"] == "approve" and row["executed"] is True, row
        assert row["action_event"] == "LADDER_TIER" and row["action_ok"] is True, row
        assert row["created_seq"] < row["decision_seq"] < row["executed_seq"], row
        assert row["action_seq"] is not None, row
        out_tar = tmp / "STEP7TASK_browser_audit.tar.gz"
        packed = control_plane.pack_audit(out_tar=str(out_tar), audit_dir=str(state.audit_dir))
        assert packed["proposals_total"] == 1 and packed["proposals_approved"] == 1, packed
        assert packed["proposals_rejected"] == 0 and packed["proposal_pending"] is False, packed
        assert out_tar.is_file() and out_tar.stat().st_size > 0, out_tar
    finally:
        control_plane.cdp_command = orig_cdp
        if saved_env is not None:
            _restore_env(saved_env)
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Proof 4: reject blocks the action (COPILOT_REJECTED), identical retry is
#          blocked (COPILOT_REJECTED_REPEAT), counters/lineage stay truthful
# ---------------------------------------------------------------------------
def test_reject_blocks_and_identical_retry_repeats_block():
    tmp = Path(tempfile.mkdtemp(prefix="step7_reject_"))
    saved_env = None
    orig_cdp = control_plane.cdp_command
    try:
        state, _token, saved_env = _make_state(tmp, "co-pilot", mode="co-pilot")
        calls = []
        control_plane.cdp_command = _fake_cdp(calls)
        action = _sensitive_delete()
        status, body = asyncio.run(control_plane._perform_action(state, action))
        assert status == 202 and body["proposal_pending"] is True, (status, body)
        pid = body["proposal_id"]
        status, decided = asyncio.run(control_plane._handle_proposal_decide(state, {
            "proposal_id": pid, "decision": "reject", "note": "do not delete",
        }))
        assert status == 200, (status, decided)
        assert decided["status"] == "rejected" and decided["decision"] == "reject", decided
        assert decided["rejected"] is True and decided["code"] == "COPILOT_REJECTED", decided
        assert decided["proposal_pending"] is False, decided
        assert decided["proposals_total"] == 1, decided
        assert decided["proposals_approved"] == 0 and decided["proposals_rejected"] == 1, decided
        # Reject also persists the fingerprint for restart-safe repeat blocking.
        stored = json.loads((state.audit_dir / "proposal_state.json").read_text(encoding="utf-8"))
        assert stored["pending"] is None and len(stored["rejected_fingerprints"]) == 1, stored
        # Zero click execution occurred during proposal + decision.
        assert not any("el.click()" in c["expr"] for c in calls), calls

        # Identical retry is blocked at the proposal gate before any CDP action.
        before = len(calls)
        status2, retry = asyncio.run(control_plane._perform_action(state, dict(action)))
        assert status2 == 403, (status2, retry)
        assert retry["code"] == "COPILOT_REJECTED_REPEAT", retry
        assert retry["decision"] == "BLOCK" and retry["status"] == "blocked", retry
        assert retry["proposal_pending"] is False, retry
        assert len(calls) == before, "rejected repeat must not touch CDP"
        entries = state.audit_entries()
        events = [e.get("event") for e in entries]
        assert "PROPOSAL_REJECTED" in events and "COPILOT_REJECTED_REPEAT" in events, events
        rejected_row = next(e for e in entries if e.get("event") == "PROPOSAL_REJECTED")
        assert rejected_row["code"] == "COPILOT_REJECTED" and rejected_row["decision"] == "REJECT", rejected_row
        assert rejected_row["proposal_id"] == pid and rejected_row["note"] == "do not delete", rejected_row
        repeat_row = next(e for e in entries if e.get("event") == "COPILOT_REJECTED_REPEAT")
        assert repeat_row["code"] == "COPILOT_REJECTED_REPEAT" and repeat_row["ok"] is False, repeat_row

        payload = state.proposal_payload()
        assert payload["proposal_pending"] is False, payload
        assert payload["proposals_total"] == 1 and payload["proposals_rejected"] == 1, payload
        summary = control_plane.build_summary(state.audit_dir)
        assert summary["proposals_total"] == 1 and summary["proposals_rejected"] == 1, summary
        assert summary["proposals_approved"] == 0 and summary["proposal_pending"] is False, summary
        lineage = summary["proposal_lineage"][0]
        assert lineage["decision"] == "reject" and lineage["executed"] is False, lineage
        assert lineage["action_event"] == "" and lineage["action_ok"] is None, lineage
        # Rejected fingerprint persists across a fresh ControlState instance.
        state_reloaded = control_plane.ControlState(
            token_file=str(state.token_file), session_file=str(state.session_file),
            policy_dir=str(state.policy_dir), audit_base=str(state.audit_base),
            cdp_url="http://127.0.0.1:1")
        status3, retry3 = asyncio.run(control_plane._perform_action(state_reloaded, dict(action)))
        assert status3 == 403 and retry3["code"] == "COPILOT_REJECTED_REPEAT", (status3, retry3)
    finally:
        control_plane.cdp_command = orig_cdp
        if saved_env is not None:
            _restore_env(saved_env)
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Proof 5: manual blocks mutations (CP_MANUAL_MODE, read-only allowed);
#          autonomous skips the proposal card for the same action while 7a/7b
#          still pause; static UI/workflow/skill contracts are wired.
# ---------------------------------------------------------------------------
def test_manual_and_autonomous_modes_and_static_contracts():
    tmp = Path(tempfile.mkdtemp(prefix="step7_modes_"))
    saved_env = None
    orig_cdp = control_plane.cdp_command
    try:
        calls = []
        control_plane.cdp_command = _fake_cdp(calls)
        # Manual mode: mutating actions refused with 403 CP_MANUAL_MODE; read_dom works.
        manual, _tok, saved_env = _make_state(tmp, "manual", mode="manual")
        status, body = asyncio.run(control_plane._perform_action(manual, _sensitive_submit()))
        assert status == 403, (status, body)
        assert body["code"] == "CP_MANUAL_MODE" and body["decision"] == "BLOCK", body
        assert body["session_mode"] == "manual", body
        assert manual.audit_entries()[-1]["event"] == "CP_MANUAL_MODE", manual.audit_entries()[-1]
        assert not any("requestSubmit" in c["expr"] for c in calls), calls
        status, body = asyncio.run(control_plane._perform_action(manual, {
            "action": "read_dom"}))
        assert status == 200 and body["status"] == "ok", (status, body)
        assert manual.proposal_payload()["proposals_total"] == 0, manual.proposal_payload()

        # Autonomous mode: same sensitive action executes directly, no proposal card.
        auto, _tok2, saved_env2 = _make_state(tmp, "auto", mode="autonomous")
        before = len(calls)
        status, body = asyncio.run(control_plane._perform_action(auto, _sensitive_submit()))
        assert status == 200 and body["ok"] is True and body["status"] == "ok", (status, body)
        assert auto.proposal_payload()["proposal_pending"] is False, auto.proposal_payload()
        assert auto.proposal_payload()["proposals_total"] == 0, auto.proposal_payload()
        assert any("requestSubmit" in c["expr"] for c in calls[before:]), calls[before:]
        assert not any(e.get("event", "").startswith("PROPOSAL_")
                       for e in auto.audit_entries()), auto.audit_entries()

        # Autonomous + paused (7b): still HTTP 423 CP_PAUSED, zero proposal/action.
        paused, _tok3, saved_env3 = _make_state(tmp, "paused", mode="autonomous", paused=True)
        before = len(calls)
        status, body = asyncio.run(control_plane._perform_action(paused, _sensitive_submit()))
        assert status == 423 and body["code"] == "CP_PAUSED", (status, body)
        assert len(calls) == before, "paused session must not touch CDP"
        assert paused.proposal_payload()["proposals_total"] == 0, paused.proposal_payload()

        # Autonomous + unvisited domain (7a): still HARD_PAUSE 409 UNVISITED_DOMAIN.
        unvisited, _tok4, saved_env4 = _make_state(
            tmp, "unvisited", mode="autonomous", allowed=["example.com"])
        status, body = asyncio.run(control_plane._perform_action(unvisited, {
            "action": "navigate", "url": "https://unknown.example/page"}))
        assert status == 409 and body["code"] == "UNVISITED_DOMAIN", (status, body)
        assert body["decision"] == "HARD_PAUSE", body
        assert unvisited.session.get("paused") is True, unvisited.session
        assert unvisited.proposal_payload()["proposals_total"] == 0, unvisited.proposal_payload()
        for env in (saved_env2, saved_env3, saved_env4):
            _restore_env(env)

        # Static contracts across factory Step-7 surfaces.
        cp_src = (HERE / "control_plane.py").read_text(encoding="utf-8")
        for token in ("/cp/proposal", "/cp/proposal/decide", "/cp/proposal/screenshot",
                      "CP_MANUAL_MODE", "COPILOT_PROPOSAL_PENDING", "COPILOT_REJECTED",
                      "COPILOT_REJECTED_REPEAT", "PROPOSAL_CREATED", "PROPOSAL_APPROVED",
                      "PROPOSAL_REJECTED", "PROPOSAL_EXECUTED", "proposal_metrics",
                      "proposal_lineage", "proposals_total", "proposals_approved",
                      "proposals_rejected", "proposal_pending", "session_mode"):
            assert token in cp_src, token
        dom_src = (HERE / "domain_policy.py").read_text(encoding="utf-8")
        for token in ("classify_action_sensitivity", "action_sensitivity_detail",
                      "sensitive_actions", "sensitive_intents", "sensitive_selectors"):
            assert token in dom_src, token
        sg_src = (HERE / "site_guidance.py").read_text(encoding="utf-8")
        for token in ("classify_action_sensitivity", "sensitive_actions",
                      "sensitive_intents", "sensitive_selectors", "requires_approval"):
            assert token in sg_src, token
        ui_src = (HERE / "chrome_ui.py").read_text(encoding="utf-8")
        for token in ("/cp_proposal", "/cp_proposal_shot", "/cp_proposal_decide",
                      "cp_proxy_get_raw", "proposal_pending", "session_mode"):
            assert token in ui_src, token
        html = (HERE / "chrome_ui_web" / "index.html").read_text(encoding="utf-8")
        for token in ("cp_mode", "cp_card", "cp_card_action", "cp_card_target",
                      "cp_card_domain", "cp_card_reason", "cp_card_shot",
                      "cp_card_approve", "cp_card_reject", "Approve &amp; Execute",
                      "Reject &amp; Block", "cp_pause", "cp_resume_trust", "cp_resume_only"):
            assert token in html, token
        js = (HERE / "chrome_ui_web" / "stream.js").read_text(encoding="utf-8")
        for token in ("session_mode", "proposal_pending", "/cp_proposal_shot",
                      "/cp_proposal_decide", "CO-PILOT", "MANUAL", "AUTONOMOUS",
                      "Approve", "Reject"):
            assert token in js, token
        wf = (ROOT / ".github" / "workflows" / "browser-live.yml").read_text(encoding="utf-8")
        for token in ("04_COPILOT_PROPOSAL_SYSTEM_PROMPT.md", "SESSION_MODE",
                      "proposals_total", "proposals_approved", "proposals_rejected",
                      "proposal_pending", "AUDIT_PROPS_TOTAL"):
            assert token in wf, token
        skill = (ROOT / ".opencode" / "skills" / "browser-agent" / "SKILL.md").read_text(encoding="utf-8")
        for token in ("autonomous", "co-pilot", "manual", "CP_MANUAL_MODE",
                      "COPILOT_PROPOSAL_PENDING", "COPILOT_REJECTED_REPEAT",
                      "/cp/proposal", "/cp_proposal_decide"):
            assert token in skill, token
        # Classifier direction check: routine never sensitive; sensitive never routine.
        import domain_policy
        assert domain_policy.classify_action_sensitivity("read_dom") is False
        assert domain_policy.classify_action_sensitivity("screenshot") is False
        assert domain_policy.classify_action_sensitivity(
            "click", intent="click generate", selector="#generate",
            url="https://example.com/app") is False
        assert domain_policy.classify_action_sensitivity(
            "submit", selector="#place-order", intent="submit order") is True
        assert domain_policy.classify_action_sensitivity(
            "click", selector="#delete-account") is True
        assert domain_policy.classify_action_sensitivity(
            "click", selector="#x", requires_approval=True) is True
    finally:
        control_plane.cdp_command = orig_cdp
        if saved_env is not None:
            _restore_env(saved_env)
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    tests = [
        ("co-pilot routine auto-executes", test_copilot_routine_auto_executes),
        ("co-pilot sensitive holds PENDING with highlight/screenshot", test_copilot_sensitive_holds_pending_with_evidence),
        ("approve executes exact action + audit lineage", test_approve_executes_exact_action_and_audit_lineage),
        ("reject blocks + identical retry repeats block", test_reject_blocks_and_identical_retry_repeats_block),
        ("manual + autonomous modes + static contracts", test_manual_and_autonomous_modes_and_static_contracts),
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
