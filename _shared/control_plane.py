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
import hmac
import json
import os
import sys
import tarfile
import tempfile
import time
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
    normalize_domain,
    normalize_domain_list,
    safe_profile_name,
)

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


def default_session(raw: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    return {
        "task_id": safe_task_id(src.get("task_id") or src.get("run_id") or "manual"),
        "run_id": str(src.get("run_id") or ""),
        "profile_name": safe_profile_name(src.get("profile_name") or "default"),
        "session_mode": normalize_session_mode(src.get("session_mode")),
        "allowed_domains": normalize_domain_list(src.get("allowed_domains")),
        "paused": bool(src.get("paused", False)),
        "started_at": str(src.get("started_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
    }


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
        self.token = load_token(str(self.token_file))
        loaded = read_json_file(self.session_file, {})
        self.session = default_session(loaded if isinstance(loaded, dict) else {})
        self.task_id = self.session["task_id"]
        self.profile_name = self.session["profile_name"]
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

    def save_session(self) -> None:
        self.session["allowed_domains"] = normalize_domain_list(
            self.session.get("allowed_domains"))
        self.session["session_mode"] = normalize_session_mode(self.session.get("session_mode"))
        self.session["paused"] = bool(self.session.get("paused", False))
        try:
            atomic_write_json(self.session_file, self.session)
        except OSError:
            pass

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
        entries = self.audit_entries()
        blocked = sum(1 for e in entries
                      if str(e.get("decision") or "").upper() in ("BLOCK", "HARD_PAUSE"))
        errors = sum(1 for e in entries
                     if e.get("ok") is False or e.get("error"))
        return {
            "status": "ok",
            "session": {
                "task_id": self.task_id,
                "run_id": self.session.get("run_id", ""),
                "profile_name": self.profile_name,
                "session_mode": normalize_session_mode(self.session.get("session_mode")),
                "allowed_domains": self.policy.allowed_domains,
                "paused": bool(self.session.get("paused", False)),
                "started_at": self.session.get("started_at", ""),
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
    summary_text = "actions=%d allowed=%d blocked=%d visited=%d errors=%d" % (
        len(entries), allowed_count, blocked_count, len(visited), error_count)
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
        "summary": summary["summary"],
    }


async def _perform_action(state: ControlState, data: Dict[str, Any]):
    action = str(data.get("action") or "").strip().lower()
    if action not in ACTIONS:
        return 400, {"status": "error", "error": "invalid action",
                     "allowed": list(ACTIONS), "action": action[:40]}
    state._seq += 1
    seq = state._seq

    def log(entry: Dict[str, Any]) -> None:
        record = {"seq": seq, "action": action}
        record.update(entry)
        state.append_audit(record)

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
            if dec == "HARD_PAUSE":
                state.session["paused"] = True
                state.save_session()
            log({"url": safe_url, "host": host, "decision": dec, "code": code,
                 "reason": str(decision.get("reason") or "")[:200],
                 "ok": False, "error": code})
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
            }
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
    state.append_audit({
        "seq": state._seq + 1,
        "action": "allow_domain",
        "decision": "ALLOW",
        "code": "ALLOWLIST_UPDATED",
        "ok": True,
        "added": added,
        "domains": list(state.policy.allowed_domains),
    })
    state._seq += 1
    return 200, {
        "status": "ok",
        "action": "allow_domain",
        "profile_name": state.profile_name,
        "allowed_domains": state.policy.allowed_domains,
        "added": added,
        "paused": False,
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

    app = web.Application()
    app.router.add_get("/cp/state", get_state)
    app.router.add_get("/cp/audit", get_audit)
    app.router.add_post("/cp/allow_domain", post_allow_domain)
    app.router.add_post("/cp/action", post_action)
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
