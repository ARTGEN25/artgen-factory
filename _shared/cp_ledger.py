#!/usr/bin/env python3
"""_shared/cp_ledger.py — Credit Ledger client for the Browser Co-Pilot.

Reads use the brain's token-gated GET action ``credit_ledger``. Writes
(``CREDIT_LEDGER_UPSERT`` / ``CREDIT_LEDGER_USE``) go through
``_shared/callback.sh post`` so they inherit its bounded ERR_BUSY/transient
retry policy (3s -> 7s -> 15s) and output masking.

For deterministic unit tests the module also supports a local/mock JSON
backend via the ``CP_LEDGER_BACKEND_FILE`` environment variable (a JSON file
holding ``{"sites": [...]}`` or a bare list). Default production mode talks
only to the Brain.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
CALLBACK = HERE / "callback.sh"
BACKEND_ENV = "CP_LEDGER_BACKEND_FILE"
DAY_MS = 86400000
PERIODS = ("daily", "monthly", "rolling_24h")


class LedgerError(RuntimeError):
    """Raised when the Credit Ledger backend is unreachable or invalid."""


def _env(name: str) -> str:
    return str(os.environ.get(name) or "").strip()


def _backend_file() -> Optional[Path]:
    raw = _env(BACKEND_ENV)
    return Path(raw) if raw else None


def _now_ms() -> int:
    return int(time.time() * 1000)


def _iso(ms: Optional[int] = None) -> str:
    stamp = time.gmtime((ms if ms is not None else _now_ms()) / 1000.0)
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", stamp)


def _parse_ms(value: Any) -> Optional[int]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        from datetime import datetime, timezone
        norm = text.replace("Z", "+00:00")
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def _normalize_period(value: Any) -> str:
    p = str(value or "").strip().lower().replace("-", "_")
    if p == "monthly":
        return "monthly"
    if p in ("rolling", "rolling_24h", "rolling24h"):
        return "rolling_24h"
    return "daily"


def _int(value: Any, default: int = 0) -> int:
    try:
        n = int(float(value))
    except Exception:
        return default
    return n if n >= 0 else default


def _reset_due(period: str, last_reset_at: Any, now_ms: int) -> bool:
    last_ms = _parse_ms(last_reset_at)
    if last_ms is None or last_ms <= 0:
        return True
    if period == "monthly":
        a = time.gmtime(last_ms / 1000.0)
        b = time.gmtime(now_ms / 1000.0)
        return (a.tm_year, a.tm_mon) != (b.tm_year, b.tm_mon)
    if period == "rolling_24h":
        return (now_ms - last_ms) >= DAY_MS
    return (last_ms // DAY_MS) != (now_ms // DAY_MS)


def _effective_status(limit: int, used: int) -> str:
    return "EXHAUSTED" if limit > 0 and used >= limit else "AVAILABLE"


def _public_site(site: Dict[str, Any]) -> Dict[str, Any]:
    limit = _int(site.get("quota_limit"), 0)
    used = _int(site.get("quota_used"), 0)
    return {
        "site_name": str(site.get("site_name") or ""),
        "quota_period": str(site.get("quota_period") or "daily"),
        "quota_limit": limit,
        "quota_used": used,
        "remaining": max(limit - used, 0) if limit > 0 else 0,
        "last_reset_at": str(site.get("last_reset_at") or ""),
        "last_used_at": str(site.get("last_used_at") or ""),
        "status": str(site.get("status") or _effective_status(limit, used)),
    }


def _normalize_site(raw: Dict[str, Any]) -> Dict[str, Any]:
    limit = _int(raw.get("quota_limit"), 0)
    used = _int(raw.get("quota_used"), 0)
    status = str(raw.get("status") or "").strip().upper()
    if status not in ("AVAILABLE", "EXHAUSTED", "DISABLED"):
        status = _effective_status(limit, used)
    return {
        "site_name": str(raw.get("site_name") or "").strip(),
        "quota_period": _normalize_period(raw.get("quota_period")),
        "quota_limit": limit,
        "quota_used": used,
        "last_reset_at": str(raw.get("last_reset_at") or ""),
        "last_used_at": str(raw.get("last_used_at") or ""),
        "status": status,
    }


def _evaluate_site(site: Dict[str, Any], now_ms: int) -> bool:
    """Apply UTC due-reset rules in place; return True when mutated."""
    changed = False
    status = str(site.get("status") or "").strip().upper()
    if status == "DISABLED":
        if site.get("status") != "DISABLED":
            site["status"] = "DISABLED"
            changed = True
        return changed
    period = _normalize_period(site.get("quota_period"))
    if period != site.get("quota_period"):
        site["quota_period"] = period
        changed = True
    if _reset_due(period, site.get("last_reset_at"), now_ms):
        site["quota_used"] = 0
        site["last_reset_at"] = _iso(now_ms)
        changed = True
    nxt = _effective_status(_int(site.get("quota_limit"), 0),
                            _int(site.get("quota_used"), 0))
    if site.get("status") != nxt:
        site["status"] = nxt
        changed = True
    return changed


def _ledger_payload(sites: List[Dict[str, Any]], site_name: Optional[str] = None) -> Dict[str, Any]:
    wanted = str(site_name or "").strip().lower()
    public: List[Dict[str, Any]] = []
    available: List[str] = []
    exhausted: List[str] = []
    disabled: List[str] = []
    for site in sites:
        name = str(site.get("site_name") or "").strip()
        if not name:
            continue
        if wanted and name.lower() != wanted:
            continue
        pub = _public_site(site)
        public.append(pub)
        if pub["status"] == "AVAILABLE":
            available.append(name)
        elif pub["status"] == "DISABLED":
            disabled.append(name)
        else:
            exhausted.append(name)
    return {
        "status": "success",
        "action": "credit_ledger",
        "sites": public,
        "available": available,
        "exhausted": exhausted,
        "disabled": disabled,
        "available_count": len(available),
        "exhausted_count": len(exhausted),
        "disabled_count": len(disabled),
    }


# ------------------------------- local JSON backend -----------------------

@contextmanager
def _locked(path: Path, exclusive: bool):
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _load_backend(path: Path) -> List[Dict[str, Any]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    except Exception as exc:
        raise LedgerError("ledger backend JSON invalid") from exc
    if isinstance(raw, dict):
        raw = raw.get("sites") or []
    if not isinstance(raw, list):
        raw = []
    sites = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        norm = _normalize_site(item)
        if norm["site_name"]:
            sites.append(norm)
    return sites


def _save_backend(path: Path, sites: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ledger_", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"sites": sites}, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _backend_get(path: Path, site_name: Optional[str] = None) -> Dict[str, Any]:
    now_ms = _now_ms()
    with _locked(path, True):
        sites = _load_backend(path)
        changed = False
        for site in sites:
            if _evaluate_site(site, now_ms):
                changed = True
        if changed:
            _save_backend(path, sites)
    return _ledger_payload(sites, site_name)


def _backend_upsert(path: Path, payload: Dict[str, Any]) -> Dict[str, Any]:
    site_name = str(payload.get("site_name") or "").strip()
    if not site_name:
        return {"status": "error", "event": "CREDIT_LEDGER_UPSERT",
                "message": "site_name is required"}
    now_ms = _now_ms()
    with _locked(path, True):
        sites = _load_backend(path)
        existing = None
        for site in sites:
            if site["site_name"].lower() == site_name.lower():
                existing = site
                break
        period = payload.get("quota_period")
        if period is None or str(period).strip() == "":
            period = existing["quota_period"] if existing else "daily"
        if payload.get("quota_limit") is None or str(payload.get("quota_limit")).strip() == "":
            limit = _int(existing.get("quota_limit"), 0) if existing else 0
        else:
            limit = _int(payload.get("quota_limit"), 0)
        if payload.get("quota_used") is None or str(payload.get("quota_used")).strip() == "":
            used = _int(existing.get("quota_used"), 0) if existing else 0
        else:
            used = _int(payload.get("quota_used"), 0)
        last_reset = str(payload.get("last_reset_at") or "").strip()
        if not last_reset:
            last_reset = (existing.get("last_reset_at") if existing else "") or _iso(now_ms)
        last_used = str(payload.get("last_used_at") or "").strip()
        if not last_used and existing:
            last_used = existing.get("last_used_at", "")
        requested = str(payload.get("status") or "").strip().upper()
        status = "DISABLED" if requested == "DISABLED" else _effective_status(limit, used)
        site = {
            "site_name": site_name,
            "quota_period": _normalize_period(period),
            "quota_limit": limit,
            "quota_used": used,
            "last_reset_at": last_reset,
            "last_used_at": last_used,
            "status": status,
        }
        if existing:
            existing.update(site)
            site = existing
        else:
            sites.append(site)
        _save_backend(path, sites)
    return {"status": "success", "event": "CREDIT_LEDGER_UPSERT",
            "site": _public_site(site)}


def _backend_use(path: Path, site_name: str, amount: int) -> Tuple[bool, Dict[str, Any]]:
    now_ms = _now_ms()
    with _locked(path, True):
        sites = _load_backend(path)
        for site in sites:
            _evaluate_site(site, now_ms)
        target = None
        for site in sites:
            if site["site_name"].lower() == site_name.lower():
                target = site
                break
        _save_backend(path, sites)
        if target is None:
            return False, {"status": "error", "event": "CREDIT_LEDGER_USE",
                           "allowed": False, "reason": "SITE_NOT_FOUND",
                           "site_name": site_name}
        pub = _public_site(target)
        if target["status"] == "DISABLED":
            return False, {"status": "success", "event": "CREDIT_LEDGER_USE",
                           "allowed": False, "reason": "SITE_DISABLED",
                           "remaining": pub["remaining"], "site": pub}
        limit = _int(target.get("quota_limit"), 0)
        used = _int(target.get("quota_used"), 0)
        if limit > 0 and (used >= limit or used + amount > limit):
            return False, {"status": "success", "event": "CREDIT_LEDGER_USE",
                           "allowed": False, "reason": "CREDIT_EXHAUSTED",
                           "remaining": pub["remaining"], "site": pub}
        before = target["status"]
        target["quota_used"] = used + amount
        target["last_used_at"] = _iso(now_ms)
        target["status"] = _effective_status(limit, target["quota_used"])
        _save_backend(path, sites)
        pub = _public_site(target)
        return True, {"status": "success", "event": "CREDIT_LEDGER_USE",
                      "allowed": True, "reason": "", "remaining": pub["remaining"],
                      "site": pub}


# ------------------------------- network backend --------------------------

def _http_get_ledger(site_name: Optional[str] = None, timeout: float = 20.0) -> Dict[str, Any]:
    url = _env("APPS_SCRIPT_URL")
    token = _env("APPS_SCRIPT_TOKEN")
    if not url or not token:
        raise LedgerError("APPS_SCRIPT_URL/APPS_SCRIPT_TOKEN not configured")
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    query.append(("token", token))
    query.append(("action", "credit_ledger"))
    if site_name:
        query.append(("site_name", str(site_name)))
    target = urllib.parse.urlunsplit((
        parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query), parts.fragment))
    req = urllib.request.Request(target, method="GET",
                                 headers={"x-artgen-token": token})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise LedgerError("ledger GET failed (HTTP %s)" % exc.code) from exc
    except Exception as exc:
        raise LedgerError("ledger GET transport failed") from exc
    try:
        data = json.loads(raw)
    except Exception as exc:
        raise LedgerError("ledger GET returned non-JSON") from exc
    if not isinstance(data, dict):
        raise LedgerError("ledger GET returned invalid payload")
    if str(data.get("status") or "").lower() == "error":
        raise LedgerError(str(data.get("message") or data.get("error") or "ledger GET error"))
    return data


def _normalize_response(data: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise LedgerError("ledger response is not a JSON object")
    if str(data.get("status") or "").lower() == "error":
        raise LedgerError(str(data.get("message") or data.get("error") or "ledger error"))
    out = dict(data)
    sites = out.get("sites")
    if not isinstance(sites, list):
        sites = []
    out["sites"] = [s for s in sites if isinstance(s, dict)]
    if "available" not in out:
        out["available"] = [s.get("site_name") for s in out["sites"]
                            if str(s.get("status") or "").upper() == "AVAILABLE"]
    if "exhausted" not in out:
        out["exhausted"] = [s.get("site_name") for s in out["sites"]
                            if str(s.get("status") or "").upper() == "EXHAUSTED"]
    return out


def _callback_post(payload: Dict[str, Any], timeout: float = 70.0) -> Dict[str, Any]:
    if not CALLBACK.is_file():
        raise LedgerError("callback.sh not found")
    env = dict(os.environ)
    env["CALLBACK_POST_JSON"] = "1"
    env.pop("VERCEL_URL", None)
    try:
        proc = subprocess.run(
            ["bash", str(CALLBACK), "post", json.dumps(payload)],
            cwd=str(HERE.parent), env=env, capture_output=True, text=True,
            timeout=timeout,
        )
    except Exception as exc:
        raise LedgerError("callback transport failed") from exc
    info = None
    for line in (proc.stdout or "").splitlines():
        if line.startswith("CALLBACK_JSON="):
            try:
                info = json.loads(line.split("=", 1)[1])
            except Exception:
                info = None
    if proc.returncode != 0 or not isinstance(info, dict):
        raise LedgerError("callback failed")
    return info


# ---------------------------------- API ------------------------------------

def get_ledger(site_name: Optional[str] = None) -> Dict[str, Any]:
    """Read the Credit Ledger (optionally one site)."""
    backend = _backend_file()
    if backend is not None:
        return _normalize_response(_backend_get(backend, site_name))
    return _normalize_response(_http_get_ledger(site_name))


def upsert_credit(site_name: str, quota_period: str = "daily",
                  quota_limit: int = 0, quota_used: Optional[int] = None,
                  status: Optional[str] = None) -> Dict[str, Any]:
    """Create/update one site's quota metadata via CREDIT_LEDGER_UPSERT."""
    name = str(site_name or "").strip()
    if not name:
        raise LedgerError("site_name is required")
    payload: Dict[str, Any] = {
        "event_type": "CREDIT_LEDGER_UPSERT",
        "site_name": name,
        "quota_period": str(quota_period or "daily"),
        "quota_limit": _int(quota_limit, 0),
    }
    if quota_used is not None:
        payload["quota_used"] = _int(quota_used, 0)
    if status:
        payload["status"] = str(status)
    backend = _backend_file()
    if backend is not None:
        return _backend_upsert(backend, payload)
    return _callback_post(payload)


# Alias kept short for callers that think of the row as a site entry.
upsert_site = upsert_credit


def pick_available_site(preferred_sites: Optional[Any] = None,
                        ledger: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Pick a usable site: preference order when given, else highest remaining.

    EXHAUSTED and DISABLED rows (and unknown names) are always skipped.
    """
    data = ledger if isinstance(ledger, dict) else get_ledger()
    sites = [s for s in (data.get("sites") or []) if isinstance(s, dict)]
    by_name: Dict[str, Dict[str, Any]] = {}
    for site in sites:
        name = str(site.get("site_name") or "").strip()
        if not name:
            continue
        status = str(site.get("status") or "").strip().upper()
        if status in ("EXHAUSTED", "DISABLED"):
            continue
        limit = _int(site.get("quota_limit"), 0)
        used = _int(site.get("quota_used"), 0)
        # A full row is unusable even if its stored status is stale AVAILABLE.
        if limit > 0 and used >= limit:
            continue
        by_name[name.lower()] = site

    preferred: List[str] = []
    if isinstance(preferred_sites, str):
        preferred = [p.strip() for p in preferred_sites.split(",") if p.strip()]
    elif isinstance(preferred_sites, (list, tuple)):
        preferred = [str(p).strip() for p in preferred_sites if str(p).strip()]

    if preferred:
        for name in preferred:
            hit = by_name.get(name.lower())
            if hit is not None:
                return str(hit.get("site_name") or name)
        return None

    if not by_name:
        return None

    def sort_key(site: Dict[str, Any]):
        limit = _int(site.get("quota_limit"), 0)
        used = _int(site.get("quota_used"), 0)
        remaining = (limit - used) if limit > 0 else 10 ** 9
        return (-remaining, str(site.get("site_name") or "").lower())

    best = sorted(by_name.values(), key=sort_key)[0]
    return str(best.get("site_name") or "")


def consume_credit(site_name: str, amount: int = 1) -> Tuple[bool, Dict[str, Any]]:
    """Atomically check-and-increment one site's used quota.

    Returns ``(allowed, info)``; ``info`` carries ``reason`` (SITE_DISABLED /
    CREDIT_EXHAUSTED), ``remaining`` and the updated ``site`` when available.
    """
    name = str(site_name or "").strip()
    try:
        qty = int(amount)
    except Exception:
        qty = 0
    if not name or qty < 1:
        return False, {"status": "error", "event": "CREDIT_LEDGER_USE",
                       "allowed": False, "reason": "INVALID_REQUEST"}
    backend = _backend_file()
    if backend is not None:
        allowed, info = _backend_use(backend, name, qty)
        return bool(allowed), info
    try:
        info = _callback_post({
            "event_type": "CREDIT_LEDGER_USE",
            "site_name": name,
            "amount": qty,
        })
    except LedgerError as exc:
        return False, {"status": "error", "event": "CREDIT_LEDGER_USE",
                       "allowed": False, "reason": "CALLBACK_ERROR",
                       "error": str(exc), "site_name": name}
    if str(info.get("status") or "").lower() == "error":
        info = dict(info)
        info["allowed"] = False
        return False, info
    allowed = bool(info.get("allowed"))
    out = dict(info)
    out["allowed"] = allowed
    return allowed, out


def _main(argv: Optional[List[str]] = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="ARTGEN Credit Ledger client")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_get = sub.add_parser("list", help="read ledger (optionally one site)")
    p_get.add_argument("--site", default=None)
    p_pick = sub.add_parser("pick", help="pick an available site")
    p_pick.add_argument("--prefer", default="")
    p_use = sub.add_parser("consume", help="consume credit")
    p_use.add_argument("site")
    p_use.add_argument("--amount", type=int, default=1)
    p_up = sub.add_parser("upsert", help="upsert a site row")
    p_up.add_argument("site")
    p_up.add_argument("--period", default="daily")
    p_up.add_argument("--limit", type=int, default=0)
    args = parser.parse_args(argv)
    try:
        if args.cmd == "list":
            out = get_ledger(args.site)
        elif args.cmd == "pick":
            pref = [x.strip() for x in args.prefer.split(",") if x.strip()]
            out = {"site": pick_available_site(pref or None)}
        elif args.cmd == "consume":
            allowed, info = consume_credit(args.site, args.amount)
            out = {"allowed": allowed, "info": info}
        else:
            out = upsert_credit(args.site, args.period, args.limit)
    except LedgerError as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, sort_keys=True))
        return 1
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
