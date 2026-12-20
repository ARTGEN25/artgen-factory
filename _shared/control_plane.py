#!/usr/bin/env python3
"""_shared/control_plane.py — Browser Control-Plane MVP (Step 1: 7a/7c/7e).

Loopback aiohttp service that gives the browser session one narrow, audited
control surface:

    GET  /cp/state          session + profile policy + audit counters
    GET  /cp/audit          append-only JSONL audit entries
    POST /cp/allow_domain   add a domain to this profile's allowlist
    POST /cp/action         navigate|read_dom|click|type|submit|screenshot|download

Auth is a per-session 32-char token in a 0600 file (/tmp/cp.token), sent as the
``x-artgen-cp-token`` request header. Every action is written locally to
``/tmp/browser_audit_<task>/audit.jsonl`` (screenshots in ``shots/``), with
ZERO per-action Brain POSTs. ``pack_audit()`` writes the final tarball
``<task>_browser_audit.tar.gz`` and a machine-readable summary for the single
``BROWSER_AUDIT`` callback.

Domain policy (``domain_policy.py``) is evaluated BEFORE any navigation or
download: http/https/about:blank are eligible; file/chrome/javascript/data and
other schemes are blocked; allowlisted or previously visited hosts pass and
are recorded per profile; unknown hosts return HARD_PAUSE (UNVISITED_DOMAIN).

CDP is called lazily against 127.0.0.1:9222, so state/audit/policy endpoints
work deterministically even when Chrome is absent.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

try:
    import aiohttp
    from aiohttp import web
except Exception:  # pragma: no cover - only needed for serve/CDP
    aiohttp = None  # type: ignore
    web = None  # type: ignore

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from domain_policy import (  # noqa: E402
    DomainPolicy,
    action_sensitivity_detail,
    normalize_domain,
    normalize_domain_list,
    parse_url,
    safe_profile_name,
)
import cp_ladder  # noqa: E402
import site_guidance  # noqa: E402

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 6081
DEFAULT_TOKEN_FILE = os.environ.get("CP_TOKEN_FILE", "/tmp/cp.token")
DEFAULT_SESSION_FILE = os.environ.get("CP_SESSION_FILE", "/tmp/cp_session.json")
DEFAULT_AUDIT_BASE = os.environ.get("BROWSER_AUDIT_BASE", "/tmp")
DEFAULT_POLICY_DIR = os.environ.get("DOMAIN_POLICY_DIR", "/tmp/artgen_domain_policy")
DEFAULT_CDP_URL = os.environ.get("CP_CDP_URL", "http://127.0.0.1:9222")
SESSION_MODES = ("autonomous", "co-pilot", "manual")
ACTIONS = ("navigate", "read_dom", "click", "type", "submit", "screenshot", "download")
AUDIT_HEADER = "x-artgen-cp-token"
STATE_RUNNING = "RUNNING"
STATE_PAUSED_HARD = "PAUSED_HARD"
STATE_HUMAN_TAKEOVER = "HUMAN_TAKEOVER"
DEFAULT_TTL_SEC = 20400


def safe_task_id(value: Any, fallback: str = "manual") -> str:
    cleaned = "".join(ch for ch in str(value or "") if ch.isalnum() or ch in "_-")[:60]
    return cleaned or fallback


def audit_dir_for(task_id: Any, audit_base: Optional[str] = None) -> Path:
    base = Path(audit_base or os.environ.get("BROWSER_AUDIT_BASE") or "/tmp")
    return base / ("browser_audit_" + safe_task_id(task_id))


def load_token(path: Optional[str] = None) -> str:
    target = Path(path or os.environ.get("CP_TOKEN_FILE") or DEFAULT_TOKEN_FILE)
    try:
        return target.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def read_json_file(path: Any, default: Any = None) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def atomic_write_json(path: Path, obj: Any, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def normalize_session_mode(value: Any) -> str:
    mode = str(value or "").strip().lower().replace("_", "-")
    if mode == "copilot":
        mode = "co-pilot"
    return mode if mode in SESSION_MODES else "autonomous"


def normalize_paused_by(value: Any) -> str:
    return "human" if str(value or "").strip().lower() == "human" else "policy"


def default_session(raw: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    paused = bool(src.get("paused", False))
    paused_by = normalize_paused_by(src.get("paused_by")) if paused else ""
    session = {
        "task_id": safe_task_id(src.get("task_id") or src.get("run_id") or "manual"),
        "run_id": str(src.get("run_id") or ""),
        "profile_name": safe_profile_name(src.get("profile_name") or "default"),
        "session_mode": normalize_session_mode(src.get("session_mode")),
        "allowed_domains": normalize_domain_list(src.get("allowed_domains")),
        "paused": paused,
        "started_at": str(src.get("started_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
        "ttl_sec": int(src.get("ttl_sec") or DEFAULT_TTL_SEC),
    }
    if paused:
        session["pause_reason"] = str(src.get("pause_reason") or "paused")[:200]
        session["paused_by"] = paused_by
    current_url = sanitize_url(src.get("current_url"))
    if current_url:
        session["current_url"] = current_url
    current_domain = normalize_domain(src.get("current_domain"))
    if current_domain:
        session["current_domain"] = current_domain
    return session


def session_state_name(session: Dict[str, Any]) -> str:
    if not session.get("paused"):
        return STATE_RUNNING
    return (STATE_HUMAN_TAKEOVER if str(session.get("paused_by") or "") == "human"
            else STATE_PAUSED_HARD)


def _as_bool(value: Any) -> bool:
    if value is True:
        return True
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _clean_note(value: Any, limit: int = 200) -> str:
    text = " ".join(str(value or "").replace("\r", " ").replace("\n", " ").split())
    return text[:limit]


def sanitize_url(raw: Any) -> str:
    """Return a log-safe URL (no query/fragment/userinfo/token)."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.lower() == "about:blank":
        return "about:blank"
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        return (scheme + ":") if scheme else ""
    host = (parts.hostname or "").lower()
    if not host:
        return scheme + "://"
    port = ""
    try:
        if parts.port:
            port = ":%d" % int(parts.port)
    except ValueError:
        port = ""
    path = parts.path or ""
    return "%s://%s%s%s" % (scheme, host, port, path)


class CDPUnavailable(Exception):
    pass


async def cdp_command(cdp_url: str, method: str, params: Optional[Dict[str, Any]] = None,
                      timeout: float = 15.0) -> Dict[str, Any]:
    """Lazy one-shot CDP command over the first page target's websocket."""
    if aiohttp is None:
        raise CDPUnavailable("aiohttp not installed")
    base = str(cdp_url or DEFAULT_CDP_URL).rstrip("/")
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5.0)) as sess:
            async with sess.get(base + "/json/list") as resp:
                targets = await resp.json(content_type=None)
    except Exception as exc:
        raise CDPUnavailable("cdp target listing unavailable") from exc
    if not isinstance(targets, list):
        raise CDPUnavailable("invalid cdp target list")
    pages = [t for t in targets if isinstance(t, dict) and t.get("type") == "page"]
    target = None
    for candidate in pages:
        if not str(candidate.get("url") or "").startswith("devtools://"):
            target = candidate
            break
    if target is None and pages:
        target = pages[0]
    ws_url = str((target or {}).get("webSocketDebuggerUrl") or "")
    if not ws_url:
        raise CDPUnavailable("no cdp page target")
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=timeout + 5.0)
        ) as sess:
            async with sess.ws_connect(ws_url, timeout=timeout, heartbeat=20) as ws:
                msg_id = 1
                await ws.send_json({"id": msg_id, "method": method, "params": params or {}})
                deadline = time.monotonic() + timeout
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise CDPUnavailable("cdp timeout")
                    msg = await ws.receive(timeout=remaining)
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        try:
                            data = json.loads(msg.data)
                        except Exception:
                            continue
                        if not isinstance(data, dict):
                            continue
                        if data.get("id") == msg_id:
                            if data.get("error"):
                                err = data.get("error") or {}
                                raise CDPUnavailable(str(err.get("message") or "cdp error")[:120])
                            return data.get("result") or {}
                    elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        raise CDPUnavailable("cdp connection closed")
    except CDPUnavailable:
        raise
    except Exception as exc:
        raise CDPUnavailable("cdp command failed") from exc


class ControlState:
    """Session/policy/audit state shared by the four HTTP endpoints."""

    def __init__(self, token_file: Optional[str] = None,
                 session_file: Optional[str] = None,
                 policy_dir: Optional[str] = None,
                 audit_base: Optional[str] = None,
                 cdp_url: Optional[str] = None):
        self.token_file = Path(token_file or os.environ.get("CP_TOKEN_FILE") or DEFAULT_TOKEN_FILE)
        self.session_file = Path(session_file or os.environ.get("CP_SESSION_FILE") or DEFAULT_SESSION_FILE)
        self.policy_dir = str(policy_dir or os.environ.get("DOMAIN_POLICY_DIR") or DEFAULT_POLICY_DIR)
        self.audit_base = str(audit_base or os.environ.get("BROWSER_AUDIT_BASE") or DEFAULT_AUDIT_BASE)
        self.cdp_url = str(cdp_url or os.environ.get("CP_CDP_URL") or DEFAULT_CDP_URL)
        self.profile_dir = Path(
            os.environ.get("BROWSER_PROFILE_DIR") or "/tmp/chrome-profile")
        self.token = load_token(str(self.token_file))
        loaded = read_json_file(self.session_file, {})
        loaded = dict(loaded) if isinstance(loaded, dict) else {}
        # Manual intent must win even if the session file was written before
        # the dispatch prompt was classified (or is stale from a republish).
        if _as_bool(os.environ.get("MANUAL_INTENT")):
            loaded["session_mode"] = "manual"
        elif not str(loaded.get("session_mode") or "").strip():
            env_mode = str(os.environ.get("SESSION_MODE") or "").strip()
            if env_mode:
                loaded["session_mode"] = env_mode
        self.session = default_session(loaded)
        self.task_id = self.session["task_id"]
        self.profile_name = self.session["profile_name"]
        self.takeover_flag = Path(
            os.environ.get("CP_TAKEOVER_FLAG_FILE")
            or os.environ.get("TAKEOVER_FLAG_FILE")
            or "/tmp/takeover.flag")
        self.takeover_done = Path(
            os.environ.get("CP_TAKEOVER_DONE_FILE")
            or os.environ.get("TAKEOVER_DONE_FILE")
            or "/tmp/takeover.done")
        self.snapshot_hook = str(os.environ.get("CP_SNAPSHOT_HOOK") or "").strip()
        self.audit_dir = audit_dir_for(self.task_id, self.audit_base)
        self._ensure_audit_dir()
        self.policy = DomainPolicy(
            self.profile_name, self.policy_dir,
            allowed_domains=self.session.get("allowed_domains"),
        )
        # Surface the effective allowlist (session + persisted profile policy).
        merged = list(self.session.get("allowed_domains") or [])
        for dom in self.policy.allowed_domains:
            if dom not in merged:
                merged.append(dom)
        self.session["allowed_domains"] = merged
        self._seq = len(read_audit(self.audit_dir))
        # Step 7 (co-pilot): one pending proposal at most; rejected action
        # fingerprints block identical retries. Only metadata is persisted
        # (the exact approved payload stays in process memory so typed text
        # never lands in the audit tarball).
        self.pending_proposal: Optional[Dict[str, Any]] = None
        self._pending_payload: Optional[Dict[str, Any]] = None
        self.rejected_proposals: List[str] = []
        self._load_proposal_state()

    def _ensure_audit_dir(self) -> None:
        self.audit_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.audit_dir, 0o700)
        except OSError:
            pass
        audit_path = self.audit_dir / "audit.jsonl"
        if not audit_path.exists():
            fd = os.open(audit_path, os.O_WRONLY | os.O_CREAT, 0o600)
            os.close(fd)
        meta_path = self.audit_dir / "meta.json"
        meta = read_json_file(meta_path, {})
        if not isinstance(meta, dict):
            meta = {}
        base_meta = {
            "task_id": self.task_id,
            "run_id": self.session.get("run_id", ""),
            "profile_name": self.profile_name,
            "session_mode": self.session.get("session_mode", "autonomous"),
            "started_at": self.session.get("started_at", ""),
        }
        if meta != base_meta:
            try:
                atomic_write_json(meta_path, base_meta)
            except OSError:
                pass

    def _proposal_state_path(self) -> Path:
        return self.audit_dir / "proposal_state.json"

    def _load_proposal_state(self) -> None:
        data = read_json_file(self._proposal_state_path(), {})
        if not isinstance(data, dict):
            return
        pending = data.get("pending")
        if isinstance(pending, dict) and str(pending.get("status") or "").upper() == "PENDING":
            self.pending_proposal = pending
        rej = data.get("rejected_fingerprints")
        if isinstance(rej, list):
            cleaned = [str(item).strip()[:64] for item in rej if str(item).strip()]
            self.rejected_proposals = cleaned[-100:]

    def _save_proposal_state(self) -> None:
        try:
            atomic_write_json(self._proposal_state_path(), {
                "pending": self.public_proposal(),
                "rejected_fingerprints": self.rejected_proposals[-100:],
                "updated_at_ms": int(time.time() * 1000),
            })
        except OSError:
            pass

    def public_proposal(self) -> Optional[Dict[str, Any]]:
        if not isinstance(self.pending_proposal, dict):
            return None
        return {
            k: v for k, v in self.pending_proposal.items()
            if not str(k).startswith("_") and k != "fingerprint"
        }

    def proposal_payload(self) -> Dict[str, Any]:
        metrics = proposal_metrics(self.audit_entries())
        pending = self.public_proposal()
        return {
            "status": "ok",
            "session_mode": normalize_session_mode(self.session.get("session_mode")),
            "proposal_pending": bool(pending),
            "proposal": pending,
            "proposal_id": str((pending or {}).get("proposal_id") or ""),
            "proposals_total": metrics["proposals_total"],
            "proposals_approved": metrics["proposals_approved"],
            "proposals_rejected": metrics["proposals_rejected"],
        }

    def state_name(self) -> str:
        return session_state_name(self.session)

    def current_domain(self) -> str:
        if self.session.get("current_url"):
            info = parse_url(self.session.get("current_url"))
            if info.get("host"):
                return str(info["host"])
        return normalize_domain(self.session.get("current_domain") or "")

    def save_session(self) -> None:
        self.session["allowed_domains"] = normalize_domain_list(
            self.session.get("allowed_domains"))
        self.session["session_mode"] = normalize_session_mode(self.session.get("session_mode"))
        self.session["paused"] = bool(self.session.get("paused", False))
        if self.session.get("current_url"):
            self.session["current_url"] = sanitize_url(self.session.get("current_url"))
        if not self.session["paused"]:
            self.session.pop("pause_reason", None)
            self.session.pop("paused_by", None)
            self.session.pop("paused_at", None)
        else:
            self.session["pause_reason"] = str(
                self.session.get("pause_reason") or "paused")[:200]
            self.session["paused_by"] = normalize_paused_by(
                self.session.get("paused_by"))
        try:
            atomic_write_json(self.session_file, self.session)
        except OSError:
            pass

    def _set_takeover_flags(self, flag_present: bool) -> None:
        try:
            if flag_present:
                if self.takeover_done.exists():
                    self.takeover_done.unlink()
                self.takeover_flag.parent.mkdir(parents=True, exist_ok=True)
                self.takeover_flag.touch()
            else:
                if self.takeover_flag.exists():
                    self.takeover_flag.unlink()
                self.takeover_done.parent.mkdir(parents=True, exist_ok=True)
                self.takeover_done.touch()
        except OSError:
            pass

    def _clear_takeover_flags_for_resume(self) -> None:
        self._set_takeover_flags(False)

    def sync_takeover_flags(self) -> None:
        """Keep /tmp/takeover.flag + /tmp/takeover.done backward compatible.

        A flag without done is a human takeover request (paused). A done marker
        releases a human pause. The lock itself is always enforced by the
        control plane's POST /cp/action gate, never by agent cooperation.
        """
        flag_on = False
        done_on = False
        try:
            flag_on = self.takeover_flag.is_file()
            done_on = self.takeover_done.is_file()
        except OSError:
            return
        paused = bool(self.session.get("paused"))
        by = str(self.session.get("paused_by") or "")
        if flag_on and not done_on and not paused:
            self.session["paused"] = True
            self.session["pause_reason"] = str(
                self.session.get("pause_reason") or "takeover")[:200]
            self.session["paused_by"] = "human"
            self.session["paused_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            self.save_session()
            self._seq += 1
            self.append_audit({
                "seq": self._seq,
                "action": "cp_pause",
                "event": "HUMAN_PAUSE",
                "code": "HUMAN_PAUSE",
                "decision": "PAUSE",
                "ok": True,
                "source": "takeover_flag",
                "reason": self.session["pause_reason"],
                "paused_by": "human",
                "state": self.state_name(),
            })
        elif done_on and paused and by == "human":
            self.session["paused"] = False
            self.save_session()
            self._seq += 1
            self.append_audit({
                "seq": self._seq,
                "action": "cp_resume",
                "event": "HUMAN_RESUME",
                "code": "HUMAN_RESUME",
                "decision": "RESUME",
                "ok": True,
                "source": "takeover_done",
                "resumed_from": STATE_HUMAN_TAKEOVER,
                "state": STATE_RUNNING,
            })

    def authorize(self, given: Optional[str]) -> bool:
        token = self.token or load_token(str(self.token_file))
        if token and token != self.token:
            self.token = token
        if not token or not given:
            return False
        return hmac.compare_digest(token, str(given))

    def append_audit(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        record = dict(entry)
        record.setdefault("ts_ms", int(time.time() * 1000))
        record.setdefault("ts", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        safe = json.dumps(record, sort_keys=True, separators=(",", ":"))
        path = self.audit_dir / "audit.jsonl"
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(safe + "\n")
                fh.flush()
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except OSError:
            pass
        return record

    def audit_entries(self) -> List[Dict[str, Any]]:
        return read_audit(self.audit_dir)

    def state_payload(self) -> Dict[str, Any]:
        self.sync_takeover_flags()
        entries = self.audit_entries()
        blocked = sum(1 for e in entries
                      if str(e.get("decision") or "").upper() in ("BLOCK", "HARD_PAUSE"))
        errors = sum(1 for e in entries
                     if e.get("ok") is False or e.get("error"))
        ladder = ladder_metrics(entries)
        st = self.state_name()
        current_domain = self.current_domain()
        props = proposal_metrics(entries)
        pending_prop = self.public_proposal()
        return {
            "status": "ok",
            "state": st,
            "cp_state": st,
            "proposal_pending": bool(pending_prop),
            "proposals_total": props["proposals_total"],
            "proposals_approved": props["proposals_approved"],
            "proposals_rejected": props["proposals_rejected"],
            "proposal": pending_prop,
            "active_session_count": 1 if self.session.get("active", True) else 0,
            "session": {
                "task_id": self.task_id,
                "run_id": self.session.get("run_id", ""),
                "profile_name": self.profile_name,
                "session_mode": normalize_session_mode(self.session.get("session_mode")),
                "allowed_domains": self.policy.allowed_domains,
                "active": True,
                "paused": bool(self.session.get("paused", False)),
                "state": st,
                "cp_state": st,
                "pause_reason": str(self.session.get("pause_reason") or ""),
                "paused_by": str(self.session.get("paused_by") or ""),
                "current_url": str(self.session.get("current_url") or ""),
                "current_domain": current_domain,
                "started_at": self.session.get("started_at", ""),
                "ttl_sec": int(self.session.get("ttl_sec") or DEFAULT_TTL_SEC),
            },
            "policy": {
                "profile_name": self.profile_name,
                "visited_domains": self.policy.visited_domains,
                "allowed_domains": self.policy.allowed_domains,
            },
            "audit": {
                "entries": len(entries),
                "blocked": blocked,
                "errors": errors,
                "dir": str(self.audit_dir),
                "tier1_hits": ladder["tier1_hits"],
                "tier2_hits": ladder["tier2_hits"],
                "tier3_hits": ladder["tier3_hits"],
                "ladder_failures": ladder["ladder_failures"],
                "guidance_updates": ladder["guidance_updates"],
                "proposals_total": props["proposals_total"],
                "proposals_approved": props["proposals_approved"],
                "proposals_rejected": props["proposals_rejected"],
                "proposal_pending": bool(pending_prop),
            },
            "ladder": ladder,
            "proposals": {
                "total": props["proposals_total"],
                "approved": props["proposals_approved"],
                "rejected": props["proposals_rejected"],
                "pending": bool(pending_prop),
                "current": pending_prop,
                "lineage": props["proposal_lineage"],
            },
        }


def read_audit(audit_dir: Any) -> List[Dict[str, Any]]:
    path = Path(audit_dir) / "audit.jsonl"
    entries: List[Dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return entries
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict):
            entries.append(obj)
    return entries


def ladder_metrics(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate Step-4 ladder counters + guidance labels from audit rows."""
    tier1 = tier2 = tier3 = failures = 0
    updates: List[str] = []
    for e in entries:
        if not isinstance(e, dict) or not e.get("ladder"):
            continue
        if e.get("event") != "LADDER_TIER":
            continue
        ok = e.get("ok") is True
        tier = int(e.get("tier") or 0)
        if ok:
            if tier == 1:
                tier1 += 1
            elif tier == 2:
                tier2 += 1
            elif tier == 3:
                tier3 += 1
        else:
            failures += 1
        if e.get("guidance_updated"):
            label = str(e.get("guidance_label") or "").strip()
            if not label:
                site = str(e.get("site_name") or "unknown")
                action = str(e.get("action") or "action")
                label = site + "/" + action
            label = label[:120]
            if label and label not in updates and len(updates) < 20:
                updates.append(label)
    return {
        "tier1_hits": tier1,
        "tier2_hits": tier2,
        "tier3_hits": tier3,
        "ladder_failures": failures,
        "guidance_updates": updates,
    }


def proposal_metrics(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate Step-7 co-pilot proposal counters + lineage from audit rows.

    Counters are derived from the append-only audit log (never a separate
    mutable counter) so summary.json and pack_audit always agree with the
    PROPOSAL -> DECISION -> ACTION trail a human can inspect.
    """
    created: List[str] = []
    approved: set = set()
    rejected: set = set()
    lineage: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        event = str(e.get("event") or "").strip().upper()
        pid = str(e.get("proposal_id") or "").strip()
        if not pid:
            continue
        if event == "PROPOSAL_CREATED":
            if pid not in lineage:
                order.append(pid)
                created.append(pid)
                lineage[pid] = {
                    "proposal_id": pid,
                    "action": str(e.get("action") or ""),
                    "target": str(e.get("target") or "")[:200],
                    "domain": str(e.get("domain") or "")[:253],
                    "created_seq": e.get("seq"),
                    "decision": "",
                    "decision_seq": None,
                    "action_event": "",
                    "action_seq": None,
                    "action_ok": None,
                    "executed": False,
                    "executed_seq": None,
                }
            continue
        if pid not in lineage:
            # Defensive: a decision/action without a local creation row still
            # counts, so a truncated audit cannot hide a proposal outcome.
            order.append(pid)
            created.append(pid)
            lineage[pid] = {
                "proposal_id": pid, "action": str(e.get("action") or ""),
                "target": str(e.get("target") or "")[:200],
                "domain": str(e.get("domain") or "")[:253],
                "created_seq": None, "decision": "", "decision_seq": None,
                "action_event": "", "action_seq": None, "action_ok": None,
                "executed": False, "executed_seq": None,
            }
        item = lineage[pid]
        if event == "PROPOSAL_APPROVED":
            approved.add(pid)
            item["decision"] = "approve"
            item["decision_seq"] = e.get("seq")
        elif event == "PROPOSAL_REJECTED":
            rejected.add(pid)
            item["decision"] = "reject"
            item["decision_seq"] = e.get("seq")
        elif event == "PROPOSAL_EXECUTED":
            item["executed"] = True
            item["executed_seq"] = e.get("seq")
            if item.get("action_event"):
                item["action_ok"] = e.get("ok")
        elif event not in ("PROPOSAL_CREATED",) and not event.startswith("PROPOSAL_"):
            # The exact action audit row written after approval, tagged with
            # proposal_id by _perform_action.
            if item.get("decision") == "approve" and not item.get("action_event"):
                item["action_event"] = event or str(e.get("action") or "action")
                item["action_seq"] = e.get("seq")
                item["action_ok"] = e.get("ok")
    pending_ids = [pid for pid in order if pid not in approved and pid not in rejected]
    return {
        "proposals_total": len(created),
        "proposals_approved": len(approved),
        "proposals_rejected": len(rejected),
        "proposal_pending": bool(pending_ids),
        "pending_proposal_ids": pending_ids,
        "proposal_lineage": [lineage[pid] for pid in order][:50],
    }


def build_summary(audit_dir: Any, meta: Optional[Dict[str, Any]] = None,
                  policy_dir: Optional[str] = None) -> Dict[str, Any]:
    folder = Path(audit_dir)
    meta = meta if isinstance(meta, dict) else (read_json_file(folder / "meta.json", {}) or {})
    entries = read_audit(folder)
    visited = set()
    blocked = set()
    blocked_count = 0
    error_count = 0
    allowed_count = 0
    action_counts: Dict[str, int] = {}
    for e in entries:
        action = str(e.get("action") or "").strip().lower()
        if action:
            action_counts[action] = action_counts.get(action, 0) + 1
        decision = str(e.get("decision") or "").upper()
        host = normalize_domain(e.get("host") or "")
        if decision in ("ALLOW", "VISITED", "ALLOWLISTED", "ABOUT_BLANK"):
            allowed_count += 1
            if host:
                visited.add(host)
        if decision in ("BLOCK", "HARD_PAUSE"):
            blocked_count += 1
            if host:
                blocked.add(host)
        if e.get("ok") is False or e.get("error"):
            error_count += 1

    profile = safe_profile_name(meta.get("profile_name") or "default")
    # Merge the profile's persisted visited hosts so the summary reflects the
    # sandbox state even if an action arrived through an external helper.
    pdir = policy_dir or os.environ.get("DOMAIN_POLICY_DIR") or DEFAULT_POLICY_DIR
    try:
        prof_state = json.loads((Path(pdir) / profile / "visited_domains.json")
                                .read_text(encoding="utf-8"))
    except Exception:
        prof_state = None
    if isinstance(prof_state, dict):
        for dom in normalize_domain_list(prof_state.get("visited_domains")):
            visited.add(dom)

    task_id = safe_task_id(meta.get("task_id") or folder.name.replace("browser_audit_", "", 1) or "manual")
    ladder = ladder_metrics(entries)
    proposals = proposal_metrics(entries)
    summary_text = (
        "actions=%d allowed=%d blocked=%d visited=%d errors=%d "
        "tier1=%d tier2=%d tier3=%d ladder_failures=%d guidance=%d "
        "proposals=%d approved=%d rejected=%d proposal_pending=%s"
    ) % (
        len(entries), allowed_count, blocked_count, len(visited), error_count,
        ladder["tier1_hits"], ladder["tier2_hits"], ladder["tier3_hits"],
        ladder["ladder_failures"], len(ladder["guidance_updates"]),
        proposals["proposals_total"], proposals["proposals_approved"],
        proposals["proposals_rejected"],
        "true" if proposals["proposal_pending"] else "false",
    )
    return {
        "task_id": task_id,
        "run_id": str(meta.get("run_id") or ""),
        "profile_name": profile,
        "session_mode": normalize_session_mode(meta.get("session_mode")),
        "visited_domains": sorted(visited),
        "blocked_domains": sorted(blocked),
        "actions": len(entries),
        "allowed_count": allowed_count,
        "blocked_count": blocked_count,
        "error_count": error_count,
        "action_counts": action_counts,
        "tier1_hits": ladder["tier1_hits"],
        "tier2_hits": ladder["tier2_hits"],
        "tier3_hits": ladder["tier3_hits"],
        "ladder_failures": ladder["ladder_failures"],
        "guidance_updates": ladder["guidance_updates"],
        "proposals_total": proposals["proposals_total"],
        "proposals_approved": proposals["proposals_approved"],
        "proposals_rejected": proposals["proposals_rejected"],
        "proposal_pending": proposals["proposal_pending"],
        "proposal_lineage": proposals["proposal_lineage"],
        "summary": summary_text,
    }


def pack_audit(out_tar: Optional[str] = None, audit_dir: Optional[str] = None,
               session_file: Optional[str] = None, policy_dir: Optional[str] = None,
               audit_base: Optional[str] = None) -> Dict[str, Any]:
    """Write summary.json and build <task>_browser_audit.tar.gz atomically.

    ``pack_audit(out_tar)`` works from /tmp/cp_session.json (or a task encoded
    in the tarball name); pass ``audit_dir`` explicitly to pack an arbitrary
    session directory.
    """
    task_hint = ""
    if out_tar:
        name = Path(str(out_tar)).name
        suffix = "_browser_audit.tar.gz"
        if name.endswith(suffix):
            task_hint = name[:-len(suffix)]
    if audit_dir is None:
        sess_path = session_file or os.environ.get("CP_SESSION_FILE") or DEFAULT_SESSION_FILE
        sess = read_json_file(sess_path, {})
        if isinstance(sess, dict) and (sess.get("task_id") or sess.get("run_id")):
            task = safe_task_id(sess.get("task_id") or sess.get("run_id"))
        elif task_hint:
            task = safe_task_id(task_hint)
        else:
            task = "manual"
            # Last-resort inference: a single audit dir under the audit base
            # (lets callers invoke pack_audit(out_tar) with no session file).
            try:
                base = Path(audit_base or os.environ.get("BROWSER_AUDIT_BASE") or DEFAULT_AUDIT_BASE)
                found = sorted(base.glob("browser_audit_*"),
                               key=lambda p: p.stat().st_mtime if p.exists() else 0)
                if found:
                    task = safe_task_id(found[-1].name[len("browser_audit_"):])
            except OSError:
                pass
        audit_dir = str(audit_dir_for(task, audit_base))
    folder = Path(audit_dir)
    folder.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(folder, 0o700)
    except OSError:
        pass
    meta_path = folder / "meta.json"
    meta = read_json_file(meta_path, {})
    if not isinstance(meta, dict) or not meta:
        meta = {
            "task_id": safe_task_id(folder.name.replace("browser_audit_", "", 1) or "manual"),
            "profile_name": "default",
            "session_mode": "autonomous",
            "started_at": "",
        }
        try:
            atomic_write_json(meta_path, meta)
        except OSError:
            pass
    audit_path = folder / "audit.jsonl"
    if not audit_path.exists():
        fd = os.open(audit_path, os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(fd)
    summary = build_summary(folder, meta=meta, policy_dir=policy_dir)
    summary_path = folder / "summary.json"
    try:
        atomic_write_json(summary_path, summary)
    except OSError:
        pass

    task_id = safe_task_id(summary.get("task_id") or "manual")
    if not out_tar:
        out_tar = str(Path(audit_base or DEFAULT_AUDIT_BASE) /
                      ("%s_browser_audit.tar.gz" % task_id))
    out_path = Path(str(out_tar))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    files: List[str] = []
    fd, tmp_name = tempfile.mkstemp(prefix=".audit_", suffix=".tar.gz",
                                    dir=str(out_path.parent))
    os.close(fd)
    try:
        os.chmod(tmp_name, 0o600)
        with tarfile.open(tmp_name, "w:gz") as tar:
            for item in sorted(folder.rglob("*")):
                if not item.is_file():
                    continue
                rel = item.relative_to(folder).as_posix()
                if rel.startswith("."):
                    continue
                tar.add(str(item), arcname=rel)
                files.append(rel)
            if "audit.jsonl" not in files:
                tar.add(str(audit_path), arcname="audit.jsonl")
                files.append("audit.jsonl")
            if "summary.json" not in files:
                tar.add(str(summary_path), arcname="summary.json")
                files.append("summary.json")
        os.replace(tmp_name, out_path)
        os.chmod(out_path, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return {
        "status": "ok",
        "task_id": task_id,
        "profile_name": summary["profile_name"],
        "out_tar": str(out_path),
        "tar_name": out_path.name,
        "bytes": out_path.stat().st_size if out_path.exists() else 0,
        "files": files,
        "visited_domains": summary["visited_domains"],
        "blocked_domains": summary["blocked_domains"],
        "actions": summary["actions"],
        "blocked_count": summary["blocked_count"],
        "error_count": summary["error_count"],
        "tier1_hits": summary["tier1_hits"],
        "tier2_hits": summary["tier2_hits"],
        "tier3_hits": summary["tier3_hits"],
        "ladder_failures": summary["ladder_failures"],
        "guidance_updates": summary["guidance_updates"],
        "proposals_total": summary.get("proposals_total", 0),
        "proposals_approved": summary.get("proposals_approved", 0),
        "proposals_rejected": summary.get("proposals_rejected", 0),
        "proposal_pending": bool(summary.get("proposal_pending", False)),
        "summary": summary["summary"],
    }


def build_brain_event(state: ControlState, event_type: str,
                      extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "event_type": str(event_type),
        "task_id": state.task_id,
        "run_id": str(state.session.get("run_id") or ""),
        "mode": "BROWSER_LIVE",
    }
    if event_type == "SESSION_PAUSED":
        body.update({
            "paused": True,
            "pause_reason": str(state.session.get("pause_reason") or "paused")[:120],
            "paused_by": str(state.session.get("paused_by") or "policy"),
        })
    elif event_type == "SESSION_RESUMED":
        body.update({
            "paused": False,
            "stage": str((extra or {}).get("stage") or "agent")[:40],
        })
    elif event_type == "LADDER_TIER" and isinstance(extra, dict):
        body.update({
            "action": str(extra.get("action") or "")[:40],
            "site_name": str(extra.get("site_name") or "")[:120],
            "intent": str(extra.get("intent") or "")[:160],
            "tier": int(extra.get("tier") or 0),
            "ok": bool(extra.get("ok")),
            "guidance_updated": bool(extra.get("guidance_updated")),
            "reason": str(extra.get("reason") or "")[:160],
        })
    if isinstance(extra, dict):
        for key in ("pause_reason", "paused_by"):
            if key in extra and key not in body:
                body[key] = str(extra.get(key) or "")[:120]
    return body


def notify_brain_sync(state: ControlState, event_type: str,
                      extra: Optional[Dict[str, Any]] = None,
                      timeout: float = 2.0) -> bool:
    """Best-effort single Brain POST (never logs URL/token, never raises)."""
    url = str(os.environ.get("APPS_SCRIPT_URL") or "").strip()
    token = str(os.environ.get("APPS_SCRIPT_TOKEN") or "").strip()
    if not url or not token:
        return False
    body = build_brain_event(state, event_type, extra)
    body["token"] = token
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json", "x-artgen-token": token},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read(512)
        return True
    except Exception:
        return False


async def _notify_brain(state: ControlState, event_type: str,
                        extra: Optional[Dict[str, Any]] = None) -> bool:
    try:
        return await asyncio.to_thread(notify_brain_sync, state, event_type, extra)
    except Exception:
        return False


def trigger_snapshot_hook(state: ControlState,
                          extra: Optional[Dict[str, Any]] = None) -> bool:
    """Run the configured resume snapshot callback hook (best effort)."""
    hook = str(state.snapshot_hook or "").strip()
    if not hook:
        return False
    payload = {
        "event_type": "BROWSER_RESUME_SNAPSHOT",
        "task_id": state.task_id,
        "run_id": str(state.session.get("run_id") or ""),
        "profile_name": state.profile_name,
        "note": _clean_note((extra or {}).get("note")),
    }
    if hook.startswith(("http://", "https://")):
        try:
            data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                hook, data=data, method="POST",
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                resp.read(256)
            return True
        except Exception:
            return False
    try:
        proc = subprocess.run(hook, shell=True, timeout=10.0,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return proc.returncode == 0
    except Exception:
        return False


async def _capture_pause_shot(state: ControlState) -> str:
    try:
        res = await cdp_command(state.cdp_url, "Page.captureScreenshot",
                                {"format": "png"}, timeout=5.0)
        b64 = str(res.get("data") or "")
        if not b64:
            return ""
        blob = base64.b64decode(b64)
        shots = state.audit_dir / "shots"
        shots.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(shots, 0o700)
        except OSError:
            pass
        name = "pause_%d.png" % int(time.time() * 1000)
        target = shots / name
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(blob)
        return "shots/" + name
    except Exception:
        return ""


async def _browser_current_url(state: ControlState) -> str:
    if aiohttp is None:
        return ""
    base = str(state.cdp_url or DEFAULT_CDP_URL).rstrip("/")
    try:
        async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=1.0)) as sess:
            async with sess.get(base + "/json/list") as resp:
                targets = await resp.json(content_type=None)
    except Exception:
        return ""
    if not isinstance(targets, list):
        return ""
    for target in targets:
        if not isinstance(target, dict) or target.get("type") != "page":
            continue
        raw = str(target.get("url") or "")
        info = parse_url(raw)
        if not info.get("error") and info.get("host"):
            return sanitize_url(raw)
    return ""


def _valid_url(raw: Any) -> str:
    info = parse_url(raw)
    if info.get("error") or not info.get("host"):
        return ""
    return sanitize_url(info.get("raw"))


async def _resolve_current_url(state: ControlState, data: Dict[str, Any]) -> str:
    for candidate in (data.get("current_url"), state.session.get("current_url")):
        valid = _valid_url(candidate)
        if valid:
            return valid
    browser_url = await _browser_current_url(state)
    if browser_url:
        return browser_url
    return ""


async def _handle_pause(state: ControlState, data: Dict[str, Any]):
    reason = _clean_note(data.get("reason") or data.get("pause_reason") or "human takeover", 200)
    if not reason:
        reason = "paused"
    paused_by = normalize_paused_by(data.get("paused_by") or "human")
    domain = normalize_domain(data.get("domain") or "")
    if domain:
        state.session["current_domain"] = domain
    if data.get("current_url"):
        valid = _valid_url(data.get("current_url"))
        if valid:
            state.session["current_url"] = valid
    state.session["paused"] = True
    state.session["pause_reason"] = reason
    state.session["paused_by"] = paused_by
    state.session["paused_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    state.save_session()
    state._set_takeover_flags(True)
    shot = ""
    if data.get("screenshot", True) is not False:
        shot = await _capture_pause_shot(state)
    state._seq += 1
    event = "HUMAN_PAUSE" if paused_by == "human" else "POLICY_PAUSE"
    st = state.state_name()
    entry: Dict[str, Any] = {
        "seq": state._seq,
        "action": "cp_pause",
        "event": event,
        "code": event,
        "decision": "PAUSE",
        "ok": True,
        "reason": reason,
        "paused_by": paused_by,
        "state": st,
        "current_domain": state.current_domain(),
    }
    if shot:
        entry["shot"] = shot
    state.append_audit(entry)
    await _notify_brain(state, "SESSION_PAUSED",
                        {"pause_reason": reason, "paused_by": paused_by})
    return 200, {
        "status": "ok",
        "action": "pause",
        "state": st,
        "cp_state": st,
        "paused": True,
        "pause_reason": reason,
        "paused_by": paused_by,
        "current_domain": state.current_domain(),
        "shot": shot,
    }


async def _handle_resume(state: ControlState, data: Dict[str, Any]):
    previous_state = state.state_name()
    allow_domain = _as_bool(data.get("allow_current_domain"))
    note = _clean_note(data.get("note"), 200)
    trusted_domain = ""
    resolved_url = ""
    if allow_domain:
        resolved_url = await _resolve_current_url(state, data)
        host = ""
        if resolved_url:
            info = parse_url(resolved_url)
            if not info.get("error") and info.get("host"):
                host = str(info["host"])
        if not host:
            hint = normalize_domain(
                data.get("domain") or state.session.get("current_domain") or "")
            if hint and hint != "*" and not hint.startswith("*."):
                host = hint
        if host:
            try:
                state.policy.record_visit(host)
                trusted_domain = host
                state.session["current_domain"] = host
            except Exception:
                trusted_domain = ""
        if resolved_url:
            state.session["current_url"] = resolved_url
    state.session["paused"] = False
    state.save_session()
    state._set_takeover_flags(False)
    state._seq += 1
    entry = {
        "seq": state._seq,
        "action": "cp_resume",
        "event": "HUMAN_RESUME",
        "code": "HUMAN_RESUME",
        "decision": "RESUME",
        "ok": True,
        "state": STATE_RUNNING,
        "resumed_from": previous_state,
        "allow_current_domain": allow_domain,
        "trusted_domain": trusted_domain,
        "note": note,
    }
    state.append_audit(entry)
    snapshot_triggered = (
        trigger_snapshot_hook(state, {"note": note}) if state.snapshot_hook else False)
    stage = _clean_note(data.get("stage") or "agent", 40) or "agent"
    await _notify_brain(state, "SESSION_RESUMED", {"stage": stage})
    return 200, {
        "status": "ok",
        "action": "resume",
        "state": STATE_RUNNING,
        "cp_state": STATE_RUNNING,
        "paused": False,
        "allow_current_domain": allow_domain,
        "trusted_domain": trusted_domain,
        "current_domain": state.current_domain(),
        "allowed_domains": state.policy.allowed_domains,
        "visited_domains": state.policy.visited_domains,
        "snapshot_hook": snapshot_triggered,
        "resumed_from": previous_state,
    }


async def _ladder_read_dom(state: ControlState, data: Dict[str, Any]) -> str:
    try:
        res = await cdp_command(state.cdp_url, "Runtime.evaluate", {
            "expression": "document.body ? document.body.innerText : ''",
            "returnByValue": True, "awaitPromise": False,
        })
    except CDPUnavailable as exc:
        raise RuntimeError("cdp_unavailable") from exc
    text = str((res.get("result") or {}).get("value") or "")
    try:
        max_chars = int(data.get("max_chars") or 20000)
    except (TypeError, ValueError):
        max_chars = 20000
    return text[:max(1, min(max_chars, 100000))]


async def _ladder_selector_exists(state: ControlState, selector: str) -> bool:
    expr = ("(() => { try { return !!document.querySelector(%s); }"
            " catch (e) { return false; } })()" % json.dumps(selector))
    try:
        res = await cdp_command(state.cdp_url, "Runtime.evaluate", {
            "expression": expr, "returnByValue": True,
        })
    except CDPUnavailable as exc:
        raise RuntimeError("cdp_unavailable") from exc
    return bool((res.get("result") or {}).get("value"))


async def _ladder_perform_selector(state: ControlState, action: str,
                                   selector: str, data: Dict[str, Any]) -> Dict[str, Any]:
    try:
        if action in ("click", "download"):
            expr = (
                "(() => { const el = document.querySelector(%s); if (!el) return false;"
                " el.scrollIntoView({block:'center'}); el.click(); return true; })()"
                % json.dumps(selector)
            )
            res = await cdp_command(state.cdp_url, "Runtime.evaluate", {
                "expression": expr, "returnByValue": True,
            })
            if not bool((res.get("result") or {}).get("value")):
                return {"ok": False, "error": "selector_not_found"}
            return {"ok": True, "status": "ok", "action": action,
                    "decision": "ALLOW", "selector_present": True}
        if action == "type":
            if data.get("text") is None:
                return {"ok": False, "error": "text_required"}
            text = str(data.get("text"))
            expr = (
                "(() => { const el = document.querySelector(%s); if (!el) return false;"
                " el.focus(); return true; })()" % json.dumps(selector)
            )
            res = await cdp_command(state.cdp_url, "Runtime.evaluate", {
                "expression": expr, "returnByValue": True,
            })
            if not bool((res.get("result") or {}).get("value")):
                return {"ok": False, "error": "selector_not_found"}
            await cdp_command(state.cdp_url, "Input.insertText", {"text": text})
            return {"ok": True, "status": "ok", "action": "type",
                    "decision": "ALLOW", "chars": len(text)}
        if action == "submit":
            expr = (
                "(() => { const el = document.querySelector(%s); if (!el) return false;"
                " if (el.requestSubmit) { el.requestSubmit(); return true; }"
                " if (el.submit) { el.submit(); return true; } return false; })()"
                % json.dumps(selector)
            )
            res = await cdp_command(state.cdp_url, "Runtime.evaluate", {
                "expression": expr, "returnByValue": True,
            })
            if not bool((res.get("result") or {}).get("value")):
                return {"ok": False, "error": "selector_not_found"}
            return {"ok": True, "status": "ok", "action": "submit",
                    "decision": "ALLOW", "selector_present": True}
        return {"ok": False, "error": "unsupported_ladder_action"}
    except CDPUnavailable as exc:
        raise RuntimeError("cdp_unavailable") from exc


async def _ladder_click_xy(state: ControlState, x: float, y: float) -> Dict[str, Any]:
    try:
        for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
            params: Dict[str, Any] = {"type": kind, "x": float(x), "y": float(y)}
            if kind != "mouseMoved":
                params.update({"button": "left", "clickCount": 1})
            await cdp_command(state.cdp_url, "Input.dispatchMouseEvent", params)
    except (CDPUnavailable, TypeError, ValueError) as exc:
        raise RuntimeError("cdp_unavailable") from exc
    return {"ok": True, "status": "ok", "action": "click", "decision": "ALLOW"}


async def _ladder_capture_screenshot(state: ControlState) -> str:
    try:
        res = await cdp_command(state.cdp_url, "Page.captureScreenshot",
                                {"format": "png"}, timeout=10.0)
    except CDPUnavailable as exc:
        raise RuntimeError("cdp_unavailable") from exc
    b64 = str(res.get("data") or "")
    if not b64:
        return ""
    try:
        base64.b64decode(b64)
    except Exception:
        return ""
    return b64


def _ladder_domain_target(state: ControlState, data: Dict[str, Any]) -> str:
    for candidate in (state.session.get("current_url"), data.get("url")):
        raw = str(candidate or "").strip()
        if not raw:
            continue
        if raw.lower() == "about:blank" or raw.lower().startswith("about:blank#"):
            return "about:blank"
        if "://" in raw:
            return raw
    host = normalize_domain(state.session.get("current_domain")
                            or data.get("site_name") or "")
    if host:
        return "https://" + host + "/"
    return ""


async def _perform_ladder_action(state: ControlState, data: Dict[str, Any],
                                 action: str, intent: str,
                                 approved_proposal: Optional[Dict[str, Any]] = None):
    # Domain policy is evaluated strictly BEFORE any ladder tier runs.
    target_url = _ladder_domain_target(state, data)
    if target_url:
        decision = state.policy.evaluate(target_url)
    else:
        decision = {
            "decision": "HARD_PAUSE", "code": "UNVISITED_DOMAIN", "host": "",
            "reason": "no current domain for ladder policy check", "url": "",
        }
    dec = str(decision.get("decision") or "").upper()
    code = str(decision.get("code") or "")
    host = str(decision.get("host") or "")
    safe_url = str(decision.get("url") or "") or sanitize_url(target_url)
    state._seq += 1
    seq = state._seq

    def log(entry: Dict[str, Any]) -> None:
        record = {"seq": seq, "action": action}
        record.update(entry)
        if approved_proposal:
            record.setdefault(
                "proposal_id", str(approved_proposal.get("proposal_id") or ""))
            record.setdefault("proposal_approved", True)
        state.append_audit(record)

    if dec != "ALLOW":
        newly_paused = False
        if dec == "HARD_PAUSE":
            newly_paused = not bool(state.session.get("paused"))
            state.session["paused"] = True
            state.session["pause_reason"] = str(code or "HARD_PAUSE")[:200]
            state.session["paused_by"] = "policy"
            if host:
                state.session["current_domain"] = host
            if safe_url and safe_url not in ("http:", "https:"):
                state.session["current_url"] = safe_url
            state.save_session()
        fields: Dict[str, Any] = {
            "url": safe_url, "host": host, "decision": dec, "code": code,
            "reason": str(decision.get("reason") or "")[:200],
            "ok": False, "error": code, "ladder": True,
        }
        if dec == "HARD_PAUSE":
            fields.update({
                "event": "POLICY_PAUSE", "paused_by": "policy",
                "state": state.state_name(),
                "pause_reason": str(state.session.get("pause_reason") or ""),
            })
        log(fields)
        if newly_paused:
            await _notify_brain(state, "SESSION_PAUSED", {
                "pause_reason": str(state.session.get("pause_reason") or ""),
                "paused_by": "policy",
            })
        status = 409 if dec == "HARD_PAUSE" else 403
        return status, {
            "status": "hard_pause" if dec == "HARD_PAUSE" else "blocked",
            "action": action, "decision": dec, "code": code, "host": host,
            "url": safe_url, "reason": str(decision.get("reason") or ""),
            "profile_name": state.profile_name,
            "paused": bool(state.session.get("paused", False)),
            "pause_reason": str(state.session.get("pause_reason") or ""),
            "paused_by": str(state.session.get("paused_by") or ""),
            "state": state.state_name(),
        }

    if host or safe_url:
        if safe_url and safe_url != "about:blank":
            state.session["current_url"] = safe_url
        if host:
            state.session["current_domain"] = host
        state.save_session()

    site = normalize_domain(data.get("site_name") or host or
                            state.session.get("current_domain") or "")
    site_key = site_guidance.sanitize_site_name(site or host or "default")
    res = await cp_ladder.run_ladder(
        action=action,
        intent=intent,
        site_name=site_key,
        selector=data.get("selector", ""),
        data=data,
        profile_dir=str(state.profile_dir),
        task_id=state.task_id,
        run_id=str(state.session.get("run_id") or ""),
        read_dom=lambda: _ladder_read_dom(state, data),
        selector_exists=lambda sel: _ladder_selector_exists(state, sel),
        perform_selector=lambda act, sel, payload: _ladder_perform_selector(
            state, act, sel, payload),
        perform_click_xy=lambda x, y, payload: _ladder_click_xy(state, x, y),
        capture_screenshot=lambda: _ladder_capture_screenshot(state),
    )
    ok = bool(res.get("ok"))
    tier = int(res.get("tier") or 0)
    guidance_updates = list(res.get("guidance_updates") or [])[:20]
    guidance_updated = bool(res.get("guidance_updated"))
    audit_entry: Dict[str, Any] = {
        "seq": seq, "action": action, "event": "LADDER_TIER",
        "ladder": True, "tier": tier,
        "tier_attempted": int(res.get("tier_attempted") or tier),
        "ok": ok, "site_name": site_key, "intent": intent[:200],
        "decision": "ALLOW" if ok else "FAIL",
        "guidance_updated": guidance_updated,
        "guidance_label": guidance_updates[0] if guidance_updates else "",
        "host": host,
    }
    if ok:
        if res.get("selector"):
            audit_entry["selector"] = str(res.get("selector"))[:200]
    else:
        failure_code = str(res.get("code") or "LADDER_FAILED")[:120]
        audit_entry["error"] = failure_code
        audit_entry["code"] = failure_code
        audit_entry["reason"] = str(res.get("reason") or "")[:200]
        if res.get("quota_denied"):
            audit_entry["quota_denied"] = True
    log(audit_entry)
    try:
        await _notify_brain(state, "LADDER_TIER", {
            "action": action,
            "site_name": site_key,
            "intent": intent,
            "tier": tier or int(res.get("tier_attempted") or 0),
            "ok": ok,
            "guidance_updated": guidance_updated,
            "reason": str(res.get("code") or res.get("reason") or ""),
        })
    except Exception:
        pass

    base: Dict[str, Any] = {
        "status": "ok" if ok else "error",
        "ok": ok,
        "action": action,
        "ladder": True,
        "tier": tier,
        "tier_attempted": int(res.get("tier_attempted") or tier),
        "tier1_hit": bool(res.get("tier1_hit")),
        "tier2_hit": bool(res.get("tier2_hit")),
        "tier3_hit": bool(res.get("tier3_hit")),
        "site_name": site_key,
        "intent": intent,
        "guidance_updated": guidance_updated,
        "guidance_updates": guidance_updates,
        "steps": res.get("steps") or [],
    }
    if res.get("selector"):
        base["selector"] = res.get("selector")
    if ok:
        base["decision"] = "ALLOW"
        exec_payload = res.get("exec") if isinstance(res.get("exec"), dict) else {}
        for key, val in exec_payload.items():
            base[key] = val
        base["status"] = "ok"
        base["ok"] = True
        base["action"] = action
        return 200, base
    failure_code = str(res.get("code") or "LADDER_FAILED")
    base["code"] = failure_code
    base["error"] = failure_code
    if res.get("reason"):
        base["reason"] = str(res.get("reason"))[:200]
    if res.get("quota_denied"):
        base["quota_denied"] = True
    status_code = (429 if failure_code == "VISION_QUOTA_EXHAUSTED"
                   else (502 if failure_code == "cdp_unavailable" else 404))
    return status_code, base


def _proposal_fingerprint(state: ControlState, data: Dict[str, Any],
                          action: str, intent: str) -> str:
    """Stable hash of the exact action scope (never stores typed text)."""
    def norm_num(value: Any) -> Any:
        try:
            return round(float(value), 3)
        except (TypeError, ValueError):
            return None

    canonical = {
        "action": action,
        "intent": str(intent or "").lower(),
        "selector": str(data.get("selector") or "").strip(),
        "url": sanitize_url(data.get("url") or "") or sanitize_url(
            state.session.get("current_url") or ""),
        "x": norm_num(data.get("x")),
        "y": norm_num(data.get("y")),
        "text_sha": (
            hashlib.sha256(str(data.get("text")).encode("utf-8")).hexdigest()[:16]
            if data.get("text") is not None else ""
        ),
        "requires_approval": _as_bool(data.get("requires_approval")),
        "domain": state.current_domain(),
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


async def _proposal_highlight(state: ControlState, data: Dict[str, Any],
                              selector: str) -> Dict[str, Any]:
    info: Dict[str, Any] = {"mode": "page", "selector": selector[:200]}
    x, y = data.get("x"), data.get("y")
    if selector:
        info["mode"] = "selector"
        if aiohttp is not None and state.cdp_url:
            expr = (
                "(() => { try { const el = document.querySelector(%s); if (!el) return null;"
                " const r = el.getBoundingClientRect(); return {x:r.x, y:r.y,"
                " width:r.width, height:r.height}; } catch (e) { return null; } })()"
                % json.dumps(selector)
            )
            try:
                res = await cdp_command(state.cdp_url, "Runtime.evaluate", {
                    "expression": expr, "returnByValue": True,
                }, timeout=3.0)
                val = (res.get("result") or {}).get("value")
                if isinstance(val, dict):
                    found = False
                    for key in ("x", "y", "width", "height"):
                        raw = val.get(key)
                        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                            info[key] = round(float(raw), 2)
                            found = True
                    if found:
                        info["mode"] = "element"
            except Exception:
                pass
    elif x is not None and y is not None:
        try:
            info.update({
                "mode": "coords",
                "x": round(float(x), 2), "y": round(float(y), 2),
                "width": 0, "height": 0,
            })
        except (TypeError, ValueError):
            info["mode"] = "coords_missing"
    elif data.get("url"):
        info["mode"] = "url"
    return info


async def _capture_proposal_shot(state: ControlState, proposal: Dict[str, Any],
                                 data: Dict[str, Any]) -> str:
    try:
        res = await cdp_command(state.cdp_url, "Page.captureScreenshot",
                                {"format": "png"}, timeout=5.0)
        b64 = str(res.get("data") or "")
        if not b64:
            return ""
        blob = base64.b64decode(b64)
        if not blob:
            return ""
        shots = state.audit_dir / "shots"
        shots.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(shots, 0o700)
        except OSError:
            pass
        pid = "".join(
            ch for ch in str(proposal.get("proposal_id") or "proposal")
            if ch.isalnum() or ch in "_-"
        )[:60] or "proposal"
        target = shots / ("proposal_%s.png" % pid)
        # Optional highlight rectangle when Pillow is available on the runner;
        # the metadata (highlight bbox) is always returned for a UI overlay.
        try:
            from PIL import Image, ImageDraw  # type: ignore
            import io
            img = Image.open(io.BytesIO(blob)).convert("RGB")
            hl = proposal.get("highlight") if isinstance(
                proposal.get("highlight"), dict) else {}
            hx, hy = hl.get("x"), hl.get("y")
            hw, hh = hl.get("width"), hl.get("height")
            if (isinstance(hx, (int, float)) and isinstance(hy, (int, float))
                    and isinstance(hw, (int, float)) and isinstance(hh, (int, float))
                    and hw > 0 and hh > 0):
                draw = ImageDraw.Draw(img)
                box = [
                    max(0, float(hx) - 4), max(0, float(hy) - 4),
                    min(img.width - 1, float(hx) + float(hw) + 4),
                    min(img.height - 1, float(hy) + float(hh) + 4),
                ]
                draw.rectangle(box, outline=(255, 64, 64), width=4)
                out = io.BytesIO()
                img.save(out, format="PNG")
                blob = out.getvalue()
        except Exception:
            pass
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(blob)
        return "shots/" + target.name
    except Exception:
        return ""


async def _build_pending_proposal(state: ControlState, data: Dict[str, Any],
                                   action: str, intent: str,
                                   detail: Dict[str, Any], fp: str,
                                   seq: int):
    domain = state.current_domain()
    if not domain and data.get("url"):
        domain = normalize_domain(data.get("url"))
    selector = str(data.get("selector") or "").strip()[:200]
    x, y = data.get("x"), data.get("y")
    if selector:
        target = selector
    elif x is not None and y is not None:
        target = "x=%s,y=%s" % (x, y)
    elif data.get("url"):
        target = sanitize_url(data.get("url"))[:300]
    else:
        target = domain or state.task_id
    reason = _clean_note(
        data.get("reason") or intent or "sensitive action requires approval", 200)
    pid = "prop_%04d_%d" % (seq, int(time.time() * 1000) % 1000000)
    highlight = await _proposal_highlight(state, data, selector)
    proposal: Dict[str, Any] = {
        "proposal_id": pid,
        "status": "PENDING",
        "action": action,
        "intent": intent[:200],
        "target": target[:300],
        "selector": selector,
        "url": sanitize_url(data.get("url") or state.session.get("current_url") or ""),
        "domain": domain,
        "reason": reason or "sensitive action requires approval",
        "highlight": highlight,
        "screenshot_path": "",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "created_at_ms": int(time.time() * 1000),
        "sensitivity": str(detail.get("reason") or "")[:120],
        "category": str(detail.get("category") or "")[:40],
        "fingerprint": fp,
    }
    proposal["screenshot_path"] = await _capture_proposal_shot(
        state, proposal, data)
    state.pending_proposal = proposal
    state._pending_payload = {
        k: v for k, v in data.items()
        if not str(k).startswith("_") and k != "token"
    }
    state._save_proposal_state()
    return proposal


def _safe_proposal_shot(state: ControlState, rel: Any) -> Optional[Path]:
    raw = str(rel or "").strip()
    if not raw or raw.startswith("/") or "\\" in raw or ".." in Path(raw).parts:
        return None
    try:
        base = (state.audit_dir / "shots").resolve()
        target = (state.audit_dir / raw).resolve()
        target.relative_to(base)
    except Exception:
        return None
    if target.suffix.lower() not in (".png", ".jpg", ".jpeg"):
        return None
    try:
        if not target.is_file() or target.stat().st_size > 8 * 1024 * 1024:
            return None
    except OSError:
        return None
    return target


async def _handle_proposal_decide(state: ControlState, data: Dict[str, Any]):
    raw_decision = str(data.get("decision") or data.get("action") or "").strip().lower()
    decision = {
        "approve": "approve", "approved": "approve", "allow": "approve",
        "reject": "reject", "rejected": "reject", "deny": "reject",
    }.get(raw_decision, "")
    if not decision:
        return 400, {
            "status": "error", "error": "invalid decision",
            "code": "INVALID_DECISION", "allowed": ["approve", "reject"],
        }
    pid = str(data.get("proposal_id") or "").strip()
    note = _clean_note(data.get("note"), 200)
    pending = state.pending_proposal
    if not isinstance(pending, dict) or not str(
            pending.get("proposal_id") or "").strip():
        return 404, {
            "status": "error", "error": "proposal_not_found",
            "code": "PROPOSAL_NOT_FOUND", "proposal_pending": False,
        }
    pending_id = str(pending.get("proposal_id") or "").strip()
    if pid and pid != pending_id:
        return 404, {
            "status": "error", "error": "proposal_not_found",
            "code": "PROPOSAL_NOT_FOUND", "proposal_id": pending_id,
            "proposal_pending": True,
        }
    if decision == "reject":
        state.pending_proposal = None
        state._pending_payload = None
        fp = str(pending.get("fingerprint") or "")
        if fp and fp not in state.rejected_proposals:
            state.rejected_proposals.append(fp)
        state.rejected_proposals = state.rejected_proposals[-100:]
        state._save_proposal_state()
        state._seq += 1
        state.append_audit({
            "seq": state._seq, "action": "proposal_decision",
            "event": "PROPOSAL_REJECTED", "code": "COPILOT_REJECTED",
            "decision": "REJECT", "ok": True, "rejected": True,
            "proposal_id": pending_id,
            "action_name": str(pending.get("action") or ""),
            "target": str(pending.get("target") or ""),
            "domain": str(pending.get("domain") or ""),
            "fingerprint": fp, "note": note, "state": state.state_name(),
        })
        metrics = proposal_metrics(state.audit_entries())
        return 200, {
            "status": "rejected", "decision": "reject",
            "code": "COPILOT_REJECTED", "proposal_id": pending_id,
            "proposal_pending": False, "rejected": True,
            "proposals_total": metrics["proposals_total"],
            "proposals_approved": metrics["proposals_approved"],
            "proposals_rejected": metrics["proposals_rejected"],
        }
    # Approve: execute the exact stored payload once (never scope-expanded by
    # the decision request).
    payload = state._pending_payload
    state.pending_proposal = None
    state._pending_payload = None
    state._save_proposal_state()
    if not isinstance(payload, dict):
        payload = {
            "action": pending.get("action"),
            "intent": pending.get("intent") or "",
            "selector": pending.get("selector") or "",
            "url": pending.get("url") or "",
            "reason": pending.get("reason") or "",
        }
        hl = pending.get("highlight") if isinstance(
            pending.get("highlight"), dict) else {}
        if hl.get("x") is not None and hl.get("y") is not None:
            payload["x"] = hl.get("x")
            payload["y"] = hl.get("y")
    state._seq += 1
    state.append_audit({
        "seq": state._seq, "action": "proposal_decision",
        "event": "PROPOSAL_APPROVED", "code": "PROPOSAL_APPROVED",
        "decision": "APPROVE", "ok": True, "proposal_id": pending_id,
        "action_name": str(pending.get("action") or ""),
        "target": str(pending.get("target") or ""),
        "domain": str(pending.get("domain") or ""),
        "note": note, "state": state.state_name(),
    })
    action_status, action_body = await _perform_action(
        state, dict(payload), approved_proposal=pending)
    ok = action_status < 400 and (action_body.get("ok") is not False)
    state._seq += 1
    state.append_audit({
        "seq": state._seq, "action": "proposal_executed",
        "event": "PROPOSAL_EXECUTED", "code": "PROPOSAL_EXECUTED",
        "decision": "EXECUTE", "ok": bool(ok), "proposal_id": pending_id,
        "action_name": str(pending.get("action") or ""),
        "target": str(pending.get("target") or ""),
        "domain": str(pending.get("domain") or ""),
        "http_status": action_status,
        "action_ok": bool(action_body.get("ok", ok)),
        "state": state.state_name(),
    })
    metrics = proposal_metrics(state.audit_entries())
    out = dict(action_body) if isinstance(action_body, dict) else {
        "status": "ok" if ok else "error"}
    out.update({
        "proposal_id": pending_id,
        "proposal_approved": True,
        "proposal_executed": True,
        "decision": "approve",
        "proposal_pending": False,
        "proposals_total": metrics["proposals_total"],
        "proposals_approved": metrics["proposals_approved"],
        "proposals_rejected": metrics["proposals_rejected"],
    })
    return action_status, out


async def _perform_action(state: ControlState, data: Dict[str, Any],
                          approved_proposal: Optional[Dict[str, Any]] = None):
    action = str(data.get("action") or "").strip().lower()
    # Step 2 enforced pause gate: while paused (PAUSED_HARD or HUMAN_TAKEOVER)
    # EVERY agent action is refused here, before validation or policy eval.
    state.sync_takeover_flags()
    if state.session.get("paused"):
        label = action or "unknown"
        state._seq += 1
        reason = str(state.session.get("pause_reason") or "paused")
        paused_by = str(state.session.get("paused_by") or "policy")
        st = state.state_name()
        state.append_audit({
            "seq": state._seq,
            "action": label,
            "event": "CP_PAUSED",
            "code": "CP_PAUSED",
            "decision": "PAUSED",
            "ok": False,
            "error": "CP_PAUSED",
            "reason": reason,
            "paused_by": paused_by,
            "state": st,
        })
        return 423, {
            "status": "paused",
            "action": label,
            "decision": "PAUSED",
            "code": "CP_PAUSED",
            "paused": True,
            "pause_reason": reason,
            "paused_by": paused_by,
            "state": st,
            "cp_state": st,
        }
    if action not in ACTIONS:
        return 400, {"status": "error", "error": "invalid action",
                     "allowed": list(ACTIONS), "action": action[:40]}
    mode = normalize_session_mode(state.session.get("session_mode"))
    if mode == "manual" and action not in ("read_dom", "screenshot"):
        state._seq += 1
        state.append_audit({
            "seq": state._seq, "action": action, "event": "CP_MANUAL_MODE",
            "code": "CP_MANUAL_MODE", "decision": "BLOCK", "ok": False,
            "error": "CP_MANUAL_MODE", "session_mode": mode,
            "reason": "manual session mode blocks agent mutations",
            "state": state.state_name(),
        })
        return 403, {
            "status": "blocked", "action": action, "decision": "BLOCK",
            "code": "CP_MANUAL_MODE", "error": "CP_MANUAL_MODE",
            "session_mode": mode, "paused": False,
            "state": state.state_name(),
        }
    state._seq += 1
    seq = state._seq

    def log(entry: Dict[str, Any]) -> None:
        record = {"seq": seq, "action": action}
        record.update(entry)
        if approved_proposal:
            record.setdefault(
                "proposal_id", str(approved_proposal.get("proposal_id") or ""))
            record.setdefault("proposal_approved", True)
        state.append_audit(record)

    intent = _clean_note(data.get("intent") or data.get("instruction") or "", 200)
    use_ladder = (_as_bool(data.get("ladder")) or _as_bool(data.get("use_ladder"))
                  or bool(intent))
    # Step 7 co-pilot proposal gate: routine actions run unchanged; sensitive
    # actions hold as a PENDING proposal until a human approves or rejects.
    # Pause (423) and domain-policy hard pauses (409) still take precedence.
    if mode == "co-pilot" and not approved_proposal:
        policy_ok = True
        probe_action = action
        if probe_action in ("navigate", "download") and str(
                data.get("url") or "").strip():
            probe = state.policy.evaluate(str(data.get("url") or "").strip(),
                                          record=False)
            if str(probe.get("decision") or "").upper() != "ALLOW":
                policy_ok = False
        elif use_ladder and probe_action in cp_ladder.LADDER_ACTIONS:
            target_url = _ladder_domain_target(state, data)
            if target_url:
                probe = state.policy.evaluate(target_url, record=False)
            else:
                probe = {"decision": "HARD_PAUSE"}
            if str(probe.get("decision") or "").upper() != "ALLOW":
                policy_ok = False
        if policy_ok:
            fp = _proposal_fingerprint(state, data, action, intent)
            site = normalize_domain(
                state.current_domain() or data.get("site_name") or
                state.profile_name)
            site_key = site_guidance.sanitize_site_name(site or "default")
            try:
                guidance = site_guidance.load_guidance(
                    site_key, str(state.profile_dir))
            except Exception:
                guidance = {}
            detail = action_sensitivity_detail(
                action=action, intent=intent,
                selector=str(data.get("selector") or ""),
                url=str(data.get("url") or state.session.get("current_url") or ""),
                site_guidance=guidance,
                requires_approval=_as_bool(data.get("requires_approval")),
            )
            if bool(detail.get("sensitive")):
                if fp and fp in state.rejected_proposals:
                    log({
                        "event": "COPILOT_REJECTED_REPEAT",
                        "code": "COPILOT_REJECTED_REPEAT",
                        "decision": "BLOCK", "ok": False,
                        "error": "COPILOT_REJECTED_REPEAT",
                        "selector": str(data.get("selector") or "")[:200],
                        "intent": intent[:200],
                    })
                    return 403, {
                        "status": "blocked", "action": action,
                        "decision": "BLOCK",
                        "code": "COPILOT_REJECTED_REPEAT",
                        "error": "COPILOT_REJECTED_REPEAT",
                        "proposal_pending": False,
                        "state": state.state_name(),
                    }
                if state.pending_proposal:
                    existing = state.public_proposal() or {}
                    return 202, {
                        "status": "pending", "action": action,
                        "decision": "PENDING",
                        "code": "COPILOT_PROPOSAL_PENDING",
                        "proposal_pending": True,
                        "proposal_id": str(existing.get("proposal_id") or ""),
                        "proposal": existing,
                        "state": state.state_name(),
                    }
                proposal = await _build_pending_proposal(
                    state, data, action, intent, detail, fp, seq)
                log({
                    "event": "PROPOSAL_CREATED",
                    "code": "COPILOT_PROPOSAL_CREATED",
                    "decision": "PENDING", "ok": True,
                    "proposal_id": proposal["proposal_id"],
                    "proposal_pending": True,
                    "selector": proposal.get("selector") or "",
                    "domain": proposal.get("domain") or "",
                    "url": proposal.get("url") or "",
                    "intent": intent[:200],
                    "reason": proposal.get("reason") or "",
                    "sensitivity": detail.get("reason") or "",
                    "category": detail.get("category") or "",
                    "target": proposal.get("target") or "",
                    "highlight": proposal.get("highlight") or {},
                    "screenshot_path": proposal.get("screenshot_path") or "",
                })
                return 202, {
                    "status": "pending", "action": action,
                    "decision": "PENDING",
                    "code": "COPILOT_PROPOSAL_PENDING",
                    "proposal_pending": True,
                    "proposal_id": proposal["proposal_id"],
                    "proposal": state.public_proposal(),
                    "reason": proposal.get("reason") or "",
                    "state": state.state_name(),
                }
    if (use_ladder and action in cp_ladder.LADDER_ACTIONS
            and not (action == "download" and str(data.get("url") or "").strip())):
        return await _perform_ladder_action(
            state, data, action, intent, approved_proposal=approved_proposal)

    if action in ("navigate", "download"):
        url = str(data.get("url") or "").strip()
        selector = str(data.get("selector") or "").strip()
        if action == "download" and not url:
            if not selector:
                return 400, {"status": "error", "error": "url or selector required",
                             "action": action}
            try:
                expr = (
                    "(() => { const el = document.querySelector(%s); if (!el) return false;"
                    " el.click(); return true; })()" % json.dumps(selector)
                )
                res = await cdp_command(state.cdp_url, "Runtime.evaluate", {
                    "expression": expr, "returnByValue": True,
                })
                clicked = bool((res.get("result") or {}).get("value"))
                if not clicked:
                    log({"decision": "ALLOW", "ok": False, "error": "selector_not_found",
                         "selector_present": True})
                    return 404, {"status": "error", "action": "download",
                                 "error": "selector_not_found"}
                log({"decision": "ALLOW", "ok": True, "selector_present": True})
                return 200, {"status": "ok", "action": "download", "decision": "ALLOW"}
            except CDPUnavailable as exc:
                log({"decision": "ALLOW", "ok": False, "error": "cdp_unavailable"})
                return 502, {"status": "error", "action": "download",
                             "error": "cdp_unavailable", "detail": str(exc)[:120]}
        if not url:
            return 400, {"status": "error", "error": "url required", "action": action}
        decision = state.policy.evaluate(url)
        dec = str(decision.get("decision") or "").upper()
        code = str(decision.get("code") or "")
        host = str(decision.get("host") or "")
        safe_url = sanitize_url(url)
        if dec != "ALLOW":
            newly_paused = False
            if dec == "HARD_PAUSE":
                newly_paused = not bool(state.session.get("paused"))
                state.session["paused"] = True
                state.session["pause_reason"] = str(
                    code or decision.get("code") or "HARD_PAUSE")[:200]
                state.session["paused_by"] = "policy"
                if host:
                    state.session["current_domain"] = host
                if safe_url and safe_url not in ("http:", "https:"):
                    state.session["current_url"] = safe_url
                state.save_session()
            log_fields = {"url": safe_url, "host": host, "decision": dec,
                          "code": code, "reason": str(decision.get("reason") or "")[:200],
                          "ok": False, "error": code}
            if dec == "HARD_PAUSE":
                log_fields.update({
                    "event": "POLICY_PAUSE",
                    "paused_by": "policy",
                    "state": state.state_name(),
                    "pause_reason": str(state.session.get("pause_reason") or ""),
                })
            log(log_fields)
            if newly_paused:
                await _notify_brain(state, "SESSION_PAUSED", {
                    "pause_reason": str(state.session.get("pause_reason") or ""),
                    "paused_by": "policy",
                })
            status = 409 if dec == "HARD_PAUSE" else 403
            return status, {
                "status": "hard_pause" if dec == "HARD_PAUSE" else "blocked",
                "action": action,
                "decision": dec,
                "code": code,
                "host": host,
                "url": safe_url,
                "reason": str(decision.get("reason") or ""),
                "profile_name": state.profile_name,
                "paused": bool(state.session.get("paused", False)),
                "pause_reason": str(state.session.get("pause_reason") or ""),
                "paused_by": str(state.session.get("paused_by") or ""),
                "state": state.state_name(),
            }
        if host or safe_url:
            state.session["current_url"] = safe_url
            if host:
                state.session["current_domain"] = host
            state.save_session()
        try:
            if action == "download":
                downloads = state.audit_dir / "downloads"
                downloads.mkdir(parents=True, exist_ok=True)
                await cdp_command(state.cdp_url, "Browser.setDownloadBehavior", {
                    "behavior": "allow", "downloadPath": str(downloads),
                    "eventsEnabled": True,
                })
                await cdp_command(state.cdp_url, "Page.navigate", {"url": url})
                log({"url": safe_url, "host": host, "decision": "ALLOW",
                     "code": code, "ok": True})
                return 200, {"status": "ok", "action": action, "decision": "ALLOW",
                             "code": code, "host": host, "url": safe_url,
                             "download_dir": "downloads"}
            res = await cdp_command(state.cdp_url, "Page.navigate", {"url": url})
            log({"url": safe_url, "host": host, "decision": "ALLOW", "code": code,
                 "ok": True})
            return 200, {"status": "ok", "action": action, "decision": "ALLOW",
                         "code": code, "host": host, "url": safe_url,
                         "frame_id": str(res.get("frameId") or "")}
        except CDPUnavailable as exc:
            log({"url": safe_url, "host": host, "decision": "ALLOW", "code": code,
                 "ok": False, "error": "cdp_unavailable"})
            return 502, {"status": "error", "action": action, "decision": "ALLOW",
                         "code": code, "host": host, "error": "cdp_unavailable",
                         "detail": str(exc)[:120]}

    if action == "read_dom":
        try:
            res = await cdp_command(state.cdp_url, "Runtime.evaluate", {
                "expression": "document.body ? document.body.innerText : ''",
                "returnByValue": True, "awaitPromise": False,
            })
            text = str((res.get("result") or {}).get("value") or "")
            try:
                max_chars = int(data.get("max_chars") or 20000)
            except (TypeError, ValueError):
                max_chars = 20000
            max_chars = max(1, min(max_chars, 100000))
            text = text[:max_chars]
            nbytes = len(text.encode("utf-8"))
            log({"decision": "ALLOW", "ok": True, "bytes": nbytes})
            return 200, {"status": "ok", "action": action, "decision": "ALLOW",
                         "text": text, "chars": len(text), "bytes": nbytes}
        except CDPUnavailable as exc:
            log({"decision": "ALLOW", "ok": False, "error": "cdp_unavailable"})
            return 502, {"status": "error", "action": action,
                         "error": "cdp_unavailable", "detail": str(exc)[:120]}

    if action == "screenshot":
        try:
            res = await cdp_command(state.cdp_url, "Page.captureScreenshot", {"format": "png"})
            b64 = str(res.get("data") or "")
            if not b64:
                raise CDPUnavailable("empty screenshot")
            blob = base64.b64decode(b64)
            shots = state.audit_dir / "shots"
            shots.mkdir(parents=True, exist_ok=True)
            name = "shot_%04d_%d.png" % (seq, int(time.time() * 1000))
            target = shots / name
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(blob)
            rel = "shots/" + name
            log({"decision": "ALLOW", "ok": True, "shot": rel, "bytes": len(blob)})
            return 200, {"status": "ok", "action": action, "decision": "ALLOW",
                         "shot": rel, "bytes": len(blob)}
        except CDPUnavailable as exc:
            log({"decision": "ALLOW", "ok": False, "error": "cdp_unavailable"})
            return 502, {"status": "error", "action": action,
                         "error": "cdp_unavailable", "detail": str(exc)[:120]}

    if action == "click":
        selector = str(data.get("selector") or "").strip()
        has_xy = data.get("x") is not None and data.get("y") is not None
        if not selector and not has_xy:
            return 400, {"status": "error", "error": "selector or x/y required",
                         "action": action}
        try:
            if selector:
                expr = (
                    "(() => { const el = document.querySelector(%s); if (!el) return false;"
                    " el.scrollIntoView({block:'center'}); el.click(); return true; })()"
                    % json.dumps(selector)
                )
                res = await cdp_command(state.cdp_url, "Runtime.evaluate", {
                    "expression": expr, "returnByValue": True,
                })
                clicked = bool((res.get("result") or {}).get("value"))
                if not clicked:
                    log({"decision": "ALLOW", "ok": False, "error": "selector_not_found",
                         "selector_present": True})
                    return 404, {"status": "error", "action": action,
                                 "error": "selector_not_found"}
            else:
                x, y = float(data.get("x")), float(data.get("y"))
                for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
                    params = {"type": kind, "x": x, "y": y}
                    if kind != "mouseMoved":
                        params.update({"button": "left", "clickCount": 1})
                    await cdp_command(state.cdp_url, "Input.dispatchMouseEvent", params)
            log({"decision": "ALLOW", "ok": True, "selector_present": bool(selector)})
            return 200, {"status": "ok", "action": action, "decision": "ALLOW"}
        except (CDPUnavailable, TypeError, ValueError) as exc:
            log({"decision": "ALLOW", "ok": False, "error": "cdp_unavailable"})
            return 502, {"status": "error", "action": action,
                         "error": "cdp_unavailable", "detail": str(exc)[:120]}

    if action == "type":
        if data.get("text") is None:
            return 400, {"status": "error", "error": "text required", "action": action}
        text = str(data.get("text"))
        selector = str(data.get("selector") or "").strip()
        try:
            if selector:
                expr = (
                    "(() => { const el = document.querySelector(%s); if (!el) return false;"
                    " el.focus(); return true; })()" % json.dumps(selector)
                )
                res = await cdp_command(state.cdp_url, "Runtime.evaluate", {
                    "expression": expr, "returnByValue": True,
                })
                if not bool((res.get("result") or {}).get("value")):
                    log({"decision": "ALLOW", "ok": False, "error": "selector_not_found",
                         "selector_present": True})
                    return 404, {"status": "error", "action": action,
                                 "error": "selector_not_found"}
            await cdp_command(state.cdp_url, "Input.insertText", {"text": text})
            # Never log typed content (it may be a credential).
            log({"decision": "ALLOW", "ok": True, "selector_present": bool(selector),
                 "text_len": len(text)})
            return 200, {"status": "ok", "action": action, "decision": "ALLOW",
                         "chars": len(text)}
        except CDPUnavailable as exc:
            log({"decision": "ALLOW", "ok": False, "error": "cdp_unavailable"})
            return 502, {"status": "error", "action": action,
                         "error": "cdp_unavailable", "detail": str(exc)[:120]}

    if action == "submit":
        selector = str(data.get("selector") or "").strip() or "form"
        try:
            expr = (
                "(() => { const el = document.querySelector(%s); if (!el) return false;"
                " if (el.requestSubmit) { el.requestSubmit(); return true; }"
                " if (el.submit) { el.submit(); return true; } return false; })()"
                % json.dumps(selector)
            )
            res = await cdp_command(state.cdp_url, "Runtime.evaluate", {
                "expression": expr, "returnByValue": True,
            })
            done = bool((res.get("result") or {}).get("value"))
            if not done:
                log({"decision": "ALLOW", "ok": False, "error": "selector_not_found",
                     "selector_present": True})
                return 404, {"status": "error", "action": action,
                             "error": "selector_not_found"}
            log({"decision": "ALLOW", "ok": True, "selector_present": True})
            return 200, {"status": "ok", "action": action, "decision": "ALLOW"}
        except CDPUnavailable as exc:
            log({"decision": "ALLOW", "ok": False, "error": "cdp_unavailable"})
            return 502, {"status": "error", "action": action,
                         "error": "cdp_unavailable", "detail": str(exc)[:120]}

    return 400, {"status": "error", "error": "invalid action"}


def _handle_allow_domain(state: ControlState, data: Dict[str, Any]):
    raw_values: List[Any] = []
    for key in ("domain", "domains", "allowed_domains", "host"):
        if key not in data or data.get(key) is None:
            continue
        val = data.get(key)
        if isinstance(val, (list, tuple, set)):
            raw_values.extend(list(val))
        else:
            raw_values.extend(str(val).split(","))
    requested = normalize_domain_list(raw_values)
    if not requested:
        return 400, {"status": "error", "error": "invalid domain",
                     "profile_name": state.profile_name}
    added: List[str] = []
    for dom in requested:
        normalized = normalize_domain(dom)
        if not normalized:
            continue
        if normalized not in state.policy.allowed_domains:
            added.append(normalized)
        try:
            state.policy.allow_domain(normalized)
        except ValueError:
            continue
    state.session["allowed_domains"] = list(state.policy.allowed_domains)
    # Human approval resolves the hard pause for this profile.
    state.session["paused"] = False
    state.save_session()
    state._set_takeover_flags(False)
    state.append_audit({
        "seq": state._seq + 1,
        "action": "allow_domain",
        "event": "HUMAN_ALLOW_DOMAIN",
        "decision": "ALLOW",
        "code": "ALLOWLIST_UPDATED",
        "ok": True,
        "added": added,
        "domains": list(state.policy.allowed_domains),
        "state": state.state_name(),
    })
    state._seq += 1
    return 200, {
        "status": "ok",
        "action": "allow_domain",
        "profile_name": state.profile_name,
        "allowed_domains": state.policy.allowed_domains,
        "added": added,
        "paused": False,
        "state": state.state_name(),
    }


def make_app(state: ControlState):
    if aiohttp is None:
        raise RuntimeError("aiohttp is required for the control plane")

    def no_store(resp):
        resp.headers["Cache-Control"] = "no-store"
        return resp

    def unauthorized():
        return no_store(web.json_response(
            {"status": "error", "error": "unauthorized"}, status=401))

    async def auth_ok(request) -> bool:
        return state.authorize(request.headers.get(AUDIT_HEADER))

    async def get_state(request):
        if not await auth_ok(request):
            return unauthorized()
        return no_store(web.json_response(state.state_payload()))

    async def get_audit(request):
        if not await auth_ok(request):
            return unauthorized()
        try:
            limit = int(request.query.get("limit") or 100)
        except ValueError:
            limit = 100
        limit = max(1, min(limit, 500))
        entries = state.audit_entries()
        total = len(entries)
        limited = entries[-limit:]
        return no_store(web.json_response({
            "status": "ok",
            "task_id": state.task_id,
            "profile_name": state.profile_name,
            "count": len(limited),
            "total": total,
            "entries": limited,
            "ladder": ladder_metrics(entries),
        }))

    async def get_screenshot(request):
        if not await auth_ok(request):
            return unauthorized()
        try:
            b64 = await _ladder_capture_screenshot(state)
        except Exception:
            b64 = ""
        if not b64:
            state._seq += 1
            state.append_audit({
                "seq": state._seq, "action": "screenshot",
                "event": "CP_SCREENSHOT", "decision": "ALLOW",
                "ok": False, "error": "cdp_unavailable",
                "source": "cp_screenshot", "state": state.state_name(),
            })
            return no_store(web.json_response({
                "status": "error", "action": "screenshot",
                "error": "cdp_unavailable", "ok": False,
            }, status=502))
        try:
            size = len(base64.b64decode(b64))
        except Exception:
            size = 0
        state._seq += 1
        state.append_audit({
            "seq": state._seq, "action": "screenshot",
            "event": "CP_SCREENSHOT", "decision": "ALLOW", "ok": True,
            "source": "cp_screenshot", "bytes": size,
            "state": state.state_name(),
        })
        return no_store(web.json_response({
            "status": "ok", "ok": True, "action": "screenshot",
            "mime_type": "image/png", "image_base64": b64,
            "bytes": size,
        }))

    async def post_allow_domain(request):
        if not await auth_ok(request):
            return unauthorized()
        try:
            data = await request.json()
        except Exception:
            return no_store(web.json_response(
                {"status": "error", "error": "invalid json"}, status=400))
        if not isinstance(data, dict):
            return no_store(web.json_response(
                {"status": "error", "error": "invalid json"}, status=400))
        status, payload = _handle_allow_domain(state, data)
        return no_store(web.json_response(payload, status=status))

    async def post_action(request):
        if not await auth_ok(request):
            return unauthorized()
        try:
            data = await request.json()
        except Exception:
            return no_store(web.json_response(
                {"status": "error", "error": "invalid json"}, status=400))
        if not isinstance(data, dict):
            return no_store(web.json_response(
                {"status": "error", "error": "invalid json"}, status=400))
        status, payload = await _perform_action(state, data)
        return no_store(web.json_response(payload, status=status))

    async def post_pause(request):
        if not await auth_ok(request):
            return unauthorized()
        try:
            data = await request.json()
        except Exception:
            data = {}
        if not isinstance(data, dict):
            return no_store(web.json_response(
                {"status": "error", "error": "invalid json"}, status=400))
        status, payload = await _handle_pause(state, data)
        return no_store(web.json_response(payload, status=status))

    async def post_resume(request):
        if not await auth_ok(request):
            return unauthorized()
        try:
            data = await request.json()
        except Exception:
            data = {}
        if not isinstance(data, dict):
            return no_store(web.json_response(
                {"status": "error", "error": "invalid json"}, status=400))
        status, payload = await _handle_resume(state, data)
        return no_store(web.json_response(payload, status=status))

    async def get_credits(request):
        if not await auth_ok(request):
            return unauthorized()
        site_name = str(request.query.get("site_name") or "").strip()
        try:
            from cp_ledger import get_ledger
            ledger = get_ledger(site_name or None)
        except Exception:
            return no_store(web.json_response(
                {"status": "error", "error": "ledger_unavailable"}, status=502))
        sites = ledger.get("sites") if isinstance(ledger.get("sites"), list) else []
        available = ledger.get("available") if isinstance(ledger.get("available"), list) else []
        exhausted = ledger.get("exhausted") if isinstance(ledger.get("exhausted"), list) else []
        disabled = ledger.get("disabled") if isinstance(ledger.get("disabled"), list) else []
        return no_store(web.json_response({
            "status": "ok",
            "action": "credits",
            "sites": sites,
            "available": available,
            "exhausted": exhausted,
            "disabled": disabled,
            "available_count": len(available),
            "exhausted_count": len(exhausted),
            "disabled_count": len(disabled),
            "task_id": state.task_id,
            "profile_name": state.profile_name,
        }))

    async def get_proposal(request):
        if not await auth_ok(request):
            return unauthorized()
        return no_store(web.json_response(state.proposal_payload()))

    async def get_proposal_screenshot(request):
        if not await auth_ok(request):
            return unauthorized()
        pending = state.pending_proposal if isinstance(
            state.pending_proposal, dict) else {}
        target = _safe_proposal_shot(state, pending.get("screenshot_path"))
        if target is None:
            return no_store(web.json_response({
                "status": "error", "error": "proposal_screenshot_missing",
                "code": "PROPOSAL_SCREENSHOT_MISSING",
                "proposal_pending": bool(pending),
            }, status=404))
        try:
            blob = target.read_bytes()
        except OSError:
            return no_store(web.json_response({
                "status": "error", "error": "proposal_screenshot_missing",
                "code": "PROPOSAL_SCREENSHOT_MISSING",
                "proposal_pending": bool(pending),
            }, status=404))
        return no_store(web.Response(body=blob, status=200,
                                    content_type="image/png",
                                    headers={"Cache-Control": "no-store"}))

    async def post_proposal_decide(request):
        if not await auth_ok(request):
            return unauthorized()
        try:
            data = await request.json()
        except Exception:
            return no_store(web.json_response(
                {"status": "error", "error": "invalid json"}, status=400))
        if not isinstance(data, dict):
            return no_store(web.json_response(
                {"status": "error", "error": "invalid json"}, status=400))
        status, payload = await _handle_proposal_decide(state, data)
        return no_store(web.json_response(payload, status=status))

    async def post_consume_credit(request):
        if not await auth_ok(request):
            return unauthorized()
        try:
            data = await request.json()
        except Exception:
            data = {}
        if not isinstance(data, dict):
            return no_store(web.json_response(
                {"status": "error", "error": "invalid json"}, status=400))
        site_name = str(data.get("site_name") or "").strip()
        if not site_name:
            return no_store(web.json_response(
                {"status": "error", "error": "site_name is required"}, status=400))
        try:
            amount = int(data.get("amount", 1))
        except Exception:
            return no_store(web.json_response(
                {"status": "error", "error": "invalid amount"}, status=400))
        if amount < 1 or amount > 10000:
            return no_store(web.json_response(
                {"status": "error", "error": "invalid amount"}, status=400))
        try:
            from cp_ledger import consume_credit
            allowed, info = consume_credit(site_name, amount)
            if not isinstance(info, dict):
                info = {}
        except Exception:
            return no_store(web.json_response(
                {"status": "error", "error": "ledger_unavailable"}, status=502))
        if str(info.get("reason") or "") == "CALLBACK_ERROR" or \
                str(info.get("reason") or "") == "INVALID_REQUEST":
            return no_store(web.json_response(
                {"status": "error", "error": "ledger_unavailable"}, status=502))
        allowed = bool(allowed)
        reason = str(info.get("reason") or "")
        event = "CREDIT_CONSUMED" if allowed else "CREDIT_EXHAUSTED"
        state._seq += 1
        entry = {
            "seq": state._seq,
            "action": "consume_credit",
            "event": event,
            "code": reason or event,
            "decision": "ALLOW" if allowed else "BLOCK",
            "ok": allowed,
            "site_name": site_name,
            "amount": amount,
            "remaining": info.get("remaining"),
            "state": state.state_name(),
        }
        if reason:
            entry["reason"] = reason
        state.append_audit(entry)
        payload = {
            "status": "ok" if allowed else "error",
            "action": "consume_credit",
            "allowed": allowed,
            "event": event,
            "site_name": site_name,
            "amount": amount,
            "remaining": info.get("remaining"),
            "site": info.get("site"),
            "state": state.state_name(),
        }
        if not allowed:
            payload["reason"] = reason or "CREDIT_EXHAUSTED"
            return no_store(web.json_response(payload, status=409))
        return no_store(web.json_response(payload, status=200))

    app = web.Application()
    app.router.add_get("/cp/state", get_state)
    app.router.add_get("/cp/audit", get_audit)
    app.router.add_get("/cp/screenshot", get_screenshot)
    app.router.add_get("/cp/credits", get_credits)
    app.router.add_get("/cp/proposal", get_proposal)
    app.router.add_get("/cp/proposal/screenshot", get_proposal_screenshot)
    app.router.add_post("/cp/allow_domain", post_allow_domain)
    app.router.add_post("/cp/proposal/decide", post_proposal_decide)
    app.router.add_post("/cp/action", post_action)
    app.router.add_post("/cp/pause", post_pause)
    app.router.add_post("/cp/resume", post_resume)
    app.router.add_post("/cp/consume_credit", post_consume_credit)
    return app


async def serve(state: ControlState, host: str, port: int) -> None:
    app = make_app(state)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    print("CONTROL_PLANE_READY host=%s port=%d" % (host, port), flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, sort_keys=True, separators=(",", ":")))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="ARTGEN browser control-plane MVP")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--token-file", default=None)
        p.add_argument("--session-file", default=None)
        p.add_argument("--policy-dir", default=None)
        p.add_argument("--audit-base", default=None)

    p_serve = sub.add_parser("serve")
    common(p_serve)
    p_serve.add_argument("--host", default=DEFAULT_HOST)
    p_serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_serve.add_argument("--cdp-url", default=DEFAULT_CDP_URL)

    p_pack = sub.add_parser("pack")
    common(p_pack)
    p_pack.add_argument("audit_dir", nargs="?")
    p_pack.add_argument("out_tar", nargs="?")

    p_summary = sub.add_parser("summary")
    p_summary.add_argument("audit_dir", nargs="?")
    p_summary.add_argument("--policy-dir", default=None)
    p_summary.add_argument("--session-file", default=None)
    p_summary.add_argument("--audit-base", default=None)

    args = parser.parse_args(argv)
    if args.cmd == "serve":
        state = ControlState(
            token_file=args.token_file, session_file=args.session_file,
            policy_dir=args.policy_dir, audit_base=args.audit_base,
            cdp_url=args.cdp_url,
        )
        try:
            asyncio.run(serve(state, args.host, args.port))
        except KeyboardInterrupt:
            return 0
        return 0
    if args.cmd == "pack":
        result = pack_audit(
            out_tar=args.out_tar, audit_dir=args.audit_dir,
            session_file=args.session_file, policy_dir=args.policy_dir,
            audit_base=args.audit_base,
        )
        _print_json(result)
        return 0
    if args.cmd == "summary":
        audit_dir = args.audit_dir
        if not audit_dir:
            sess_path = args.session_file or DEFAULT_SESSION_FILE
            sess = read_json_file(sess_path, {})
            task = safe_task_id((sess or {}).get("task_id") or (sess or {}).get("run_id")
                                if isinstance(sess, dict) else "manual")
            audit_dir = str(audit_dir_for(task, args.audit_base))
        result = build_summary(audit_dir, policy_dir=args.policy_dir)
        _print_json(result)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
