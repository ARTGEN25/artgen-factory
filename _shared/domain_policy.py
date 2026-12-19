#!/usr/bin/env python3
"""_shared/domain_policy.py — per-profile domain sandboxing (Phase 7a).

The Browser Control-Plane asks this policy before every navigation/download:

  * ``http://``, ``https://`` and ``about:blank`` are eligible.
  * ``file://``, ``chrome://``, ``javascript:``, ``data:`` (and every other
    non-web scheme) are hard-blocked.
  * A hostname on the session allowlist is permitted and recorded as visited.
  * A hostname already in this profile's ``visited_domains.json`` is permitted.
  * Anything else returns ``HARD_PAUSE`` with code ``UNVISITED_DOMAIN`` so the
    control plane stops before touching an unknown/untrusted domain.

State is stored per profile (``<state_dir>/<profile>/visited_domains.json``),
so one profile can never inherit another profile's visited/allow history.
Writes are atomic and the file is chmod 0600.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import urlsplit

DEFAULT_STATE_DIR = "/tmp/artgen_domain_policy"
ALLOWED_SCHEMES = ("http", "https")
BLOCKED_SCHEMES = ("file", "chrome", "javascript", "data", "view-source", "blob", "filesystem")

PROFILE_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
DOMAIN_RE = re.compile(r"^[a-z0-9*][a-z0-9.*-]{0,252}$")
_WILDCARD_PREFIX = "*."


def safe_profile_name(value: Any) -> str:
    raw = str(value or "").strip()
    if PROFILE_RE.match(raw):
        return raw
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", raw)[:40]
    return cleaned or "default"


# Step 7 (co-pilot): routine vs sensitive classification. The classifier is
# pure/deterministic and never calls the network: control_plane.py uses it to
# decide whether a co-pilot action may auto-run or must become a human-approved
# PROPOSAL. Short words are matched on word boundaries ("payload" is not
# "pay"; "author" is not "auth").
_ROUTINE_ACTIONS = ("read_dom", "screenshot")
_ALWAYS_SENSITIVE_ACTIONS = (
    "submit", "payment", "checkout", "purchase", "delete", "publish",
    "login", "logout", "signin", "sign-in", "signup", "sign-up", "auth",
    "pay", "buy", "order", "transfer", "register",
)
_SENSITIVE_MARKERS = (
    r"submit", r"payment", r"checkout", r"purchase", r"delete", r"remove",
    r"destroy", r"publish", r"login", r"log[ -]?in", r"signin", r"sign[ -]?in",
    r"signup", r"sign[ -]?up", r"logout", r"log[ -]?out", r"auth(?:enticate|orize)?",
    r"password", r"passwd", r"credential", r"transfer", r"confirm", r"billing",
    r"checkout", r"credit[ -]?card", r"personal[ -]?data", r"bank", r"invoice",
    r"pay", r"buy", r"order", r"card", r"cvv", r"ssn",
)
_PERSONAL_DATA_MARKERS = (
    r"e-?mail", r"password", r"passwd", r"phone", r"mobile", r"address",
    r"zip", r"postal", r"credit[ -]?card", r"card", r"cvv", r"ssn",
    r"social security", r"birth", r"dob", r"passport", r"iban", r"bank",
    r"routing", r"billing", r"personal", r"full[ -]?name", r"first[ -]?name",
    r"last[ -]?name", r"username", r"login", r"sign[ -]?in", r"credential",
    r"secret", r"pin",
)
_SENSITIVE_SELECTOR_MARKERS = (
    r"submit", r"pay", r"payment", r"checkout", r"purchase", r"buy", r"order",
    r"delete", r"remove", r"destroy", r"publish", r"login", r"signin",
    r"sign[ -]?in", r"logout", r"auth", r"password", r"passwd", r"credential",
    r"account", r"billing", r"credit", r"card", r"cvv", r"confirm", r"transfer",
    r"register", r"signup", r"email", r"phone", r"address",
)


def _sensitivity_text(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return ""
    # Selectors use -/_ separators (#submit-btn, .checkout_button); turn them
    # into spaces so word-boundary markers still match.
    return re.sub(r"[-_]+", " ", text)


def _matches_any(text: str, patterns: Iterable[str]) -> str:
    if not text:
        return ""
    for raw in patterns:
        try:
            if re.search(r"(?:^|[^a-z0-9])" + raw + r"(?:$|[^a-z0-9])", text):
                return raw.replace("\\", "")
        except re.error:
            continue
    return ""


def action_sensitivity_detail(action: Any, intent: Any = "", selector: Any = "",
                              url: Any = "", site_guidance: Any = None,
                              requires_approval: bool = False) -> Dict[str, Any]:
    """Explain whether an action is sensitive under co-pilot mode.

    Returns ``{"sensitive": bool, "reason": str, "category": str}``.
    Routine actions (read_dom, screenshot, non-sensitive navigate/click/type/
    download) are False; submit/payment/checkout/purchase/delete/publish/
    login/auth, personal-data forms, guidance-tagged sensitive intents or
    selectors, and explicit ``requires_approval=True`` are True.
    """
    act = str(action or "").strip().lower().replace("_", "_")
    act_norm = act.replace("-", "_")
    intent_text = _sensitivity_text(intent)
    selector_l = str(selector or "").strip().lower()
    selector_text = _sensitivity_text(selector)
    url_text = _sensitivity_text(url)
    guidance = site_guidance if isinstance(site_guidance, dict) else {}

    if requires_approval:
        return {"sensitive": True, "reason": "requires_approval", "category": "explicit"}

    if guidance.get("requires_approval") is True:
        return {"sensitive": True, "reason": "guidance_requires_approval",
                "category": "guidance"}

    def _as_list(key: str) -> List[str]:
        raw = guidance.get(key)
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, (list, tuple)):
            return []
        return [str(item or "").strip().lower() for item in raw if str(item or "").strip()]

    g_actions = _as_list("sensitive_actions")
    if act and any(act == item or act.replace("-", "_") == item.replace("-", "_")
                   for item in g_actions):
        return {"sensitive": True, "reason": "guidance_sensitive_action:" + act,
                "category": "guidance"}

    g_intents = _as_list("sensitive_intents")
    for item in g_intents:
        if item and (item in intent_text or _matches_any(intent_text, (re.escape(item),))):
            return {"sensitive": True, "reason": "guidance_sensitive_intent",
                    "category": "guidance"}

    g_selectors = _as_list("sensitive_selectors")
    for item in g_selectors:
        if not item:
            continue
        item_text = _sensitivity_text(item)
        if selector_l and (item == selector_l or item in selector_l or
                           selector_l in item or
                           (item_text and item_text in selector_text)):
            return {"sensitive": True, "reason": "guidance_sensitive_selector",
                    "category": "guidance"}

    g_sensitive = _as_list("sensitive")
    for item in g_sensitive:
        if not item:
            continue
        if (item in (act, act_norm) or item in intent_text or item == selector_l or
                (selector_l and item in selector_l) or item in url_text):
            return {"sensitive": True, "reason": "guidance_tagged_sensitive",
                    "category": "guidance"}

    if act in _ROUTINE_ACTIONS or act_norm in _ROUTINE_ACTIONS:
        return {"sensitive": False, "reason": "routine_read_only", "category": "routine"}

    if act in _ALWAYS_SENSITIVE_ACTIONS or act_norm in _ALWAYS_SENSITIVE_ACTIONS:
        return {"sensitive": True, "reason": "sensitive_action:" + (act or "unknown"),
                "category": "action"}

    marker = _matches_any(act.replace("_", " "), _SENSITIVE_MARKERS)
    if marker:
        return {"sensitive": True, "reason": "sensitive_action:" + marker,
                "category": "action"}

    marker = _matches_any(intent_text, _SENSITIVE_MARKERS)
    if marker:
        return {"sensitive": True, "reason": "sensitive_intent:" + marker,
                "category": "intent"}

    marker = _matches_any(selector_text, _SENSITIVE_SELECTOR_MARKERS)
    if marker:
        return {"sensitive": True, "reason": "sensitive_selector:" + marker,
                "category": "selector"}

    if act in ("type", "click", "submit", "navigate"):
        marker = _matches_any(selector_text, _PERSONAL_DATA_MARKERS) or \
            _matches_any(intent_text, _PERSONAL_DATA_MARKERS)
        if marker:
            return {"sensitive": True, "reason": "personal_data:" + marker,
                    "category": "personal_data"}

    # Navigation/download on an allowed or visited domain is routine by
    # itself; only a sensitive intent/selector/guidance tag above promotes it.
    # (A login *page* URL is not a login action — Step 2's trusted-domain
    # retry must stay a plain 7a navigation.)

    return {"sensitive": False, "reason": "routine", "category": "routine"}


def classify_action_sensitivity(action: Any, intent: Any = "", selector: Any = "",
                                url: Any = "", site_guidance: Any = None,
                                requires_approval: bool = False) -> bool:
    """Boolean wrapper around action_sensitivity_detail (Step 7 co-pilot)."""
    return bool(action_sensitivity_detail(
        action, intent, selector, url, site_guidance, requires_approval
    ).get("sensitive"))


def normalize_domain(value: Any) -> str:
    """Normalize a hostname / URL / wildcard entry to a bare lowercase domain."""
    raw = str(value or "").strip().lower()
    if not raw:
        return ""
    if "://" in raw:
        try:
            raw = urlsplit(raw).netloc
        except ValueError:
            return ""
    else:
        raw = raw.split("/")[0].split("?")[0].split("#")[0]
    if "@" in raw:
        raw = raw.rsplit("@", 1)[-1]
    if raw.startswith("[") and "]" in raw:
        raw = raw[1:raw.index("]")]
    elif raw.count(":") == 1:
        raw = raw.split(":", 1)[0]
    raw = raw.strip().rstrip(".")
    if not raw:
        return ""
    if raw != "*" and "*" in raw and not raw.startswith(_WILDCARD_PREFIX):
        return ""
    if not DOMAIN_RE.match(raw):
        return ""
    return raw


def normalize_domain_list(value: Any) -> List[str]:
    """Accept a list, tuple or comma/whitespace separated string."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        parts: Iterable[Any] = value
    else:
        parts = re.split(r"[\s,]+", str(value))
    out: List[str] = []
    for part in parts:
        dom = normalize_domain(part)
        if dom and dom not in out:
            out.append(dom)
        if len(out) >= 50:
            break
    return out


def domain_matches(host: str, entry: str) -> bool:
    host = normalize_domain(host)
    ent = normalize_domain(entry)
    if not host or not ent:
        return False
    if ent == "*":
        return True
    if ent.startswith(_WILDCARD_PREFIX):
        base = ent[2:]
        return bool(base) and (host == base or host.endswith("." + base))
    return host == ent or host.endswith("." + ent)


def is_allowlisted(host: str, allowed_domains: Any) -> bool:
    entries = normalize_domain_list(allowed_domains)
    return any(domain_matches(host, entry) for entry in entries)


def safe_url(raw: Any) -> str:
    """Log-safe URL: no query/fragment/userinfo (tokens often ride in query)."""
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
    return "%s://%s%s%s" % (scheme, host, port, parts.path or "")


def parse_url(url: Any) -> Dict[str, Any]:
    """Classify a URL without touching the network.

    Returns a dict with ``scheme``, ``host``, ``allowed_about`` and ``error``.
    """
    raw = str(url or "").strip()
    if not raw:
        return {"raw": "", "scheme": "", "host": "", "allowed_about": False, "error": "empty url"}
    lower = raw.lower()
    if lower == "about:blank" or lower.startswith("about:blank#"):
        return {"raw": raw, "scheme": "about", "host": "", "allowed_about": True, "error": ""}
    try:
        parts = urlsplit(raw)
    except ValueError:
        return {"raw": raw, "scheme": "", "host": "", "allowed_about": False, "error": "invalid url"}
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower().rstrip(".")
    if scheme not in ALLOWED_SCHEMES:
        return {"raw": raw, "scheme": scheme, "host": host, "allowed_about": False,
                "error": "blocked scheme"}
    if not host or not DOMAIN_RE.match(host) or "*" in host:
        return {"raw": raw, "scheme": scheme, "host": host, "allowed_about": False,
                "error": "invalid host"}
    return {"raw": raw, "scheme": scheme, "host": host, "allowed_about": False, "error": ""}


class DomainPolicy:
    """Per-profile visited-domain + allowlist policy with atomic persistence."""

    def __init__(self, profile_name: str = "default", state_dir: Optional[str] = None,
                 allowed_domains: Any = None):
        self.profile_name = safe_profile_name(profile_name)
        base = Path(state_dir or os.environ.get("DOMAIN_POLICY_DIR") or DEFAULT_STATE_DIR)
        self.state_path = base / self.profile_name / "visited_domains.json"
        self._visited: List[str] = []
        self._allowed: List[str] = []
        self._load()
        for dom in normalize_domain_list(allowed_domains):
            if dom not in self._allowed:
                self._allowed.append(dom)

    def _load(self) -> None:
        try:
            raw = self.state_path.read_text(encoding="utf-8")
        except OSError:
            return
        try:
            data = json.loads(raw)
        except Exception:
            return
        if isinstance(data, list):
            self._visited = normalize_domain_list(data)
            return
        if not isinstance(data, dict):
            return
        self._visited = normalize_domain_list(data.get("visited_domains") or [])
        self._allowed = normalize_domain_list(data.get("allowed_domains") or [])

    def _persist(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.state_path.parent, 0o700)
        except OSError:
            pass
        payload = {
            "profile": self.profile_name,
            "visited_domains": sorted(set(self._visited)),
            "allowed_domains": list(self._allowed),
            "updated_at_ms": int(time.time() * 1000),
        }
        fd, tmp_name = tempfile.mkstemp(prefix=".visited_", dir=str(self.state_path.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, sort_keys=True)
                fh.write("\n")
            os.replace(tmp_name, self.state_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    @property
    def visited_domains(self) -> List[str]:
        return sorted(set(self._visited))

    @property
    def allowed_domains(self) -> List[str]:
        return list(self._allowed)

    def record_visit(self, host_or_url: Any, persist: bool = True) -> str:
        host = normalize_domain(host_or_url)
        if not host:
            return ""
        if host not in self._visited:
            self._visited.append(host)
            if persist:
                try:
                    self._persist()
                except OSError:
                    pass
        return host

    def allow_domain(self, domain_or_url: Any) -> str:
        dom = normalize_domain(domain_or_url)
        if not dom:
            raise ValueError("invalid domain")
        if dom not in self._allowed:
            self._allowed.append(dom)
        # An exact host becomes immediately usable too; wildcards only extend
        # the allowlist so future matches get recorded when actually visited.
        if dom != "*" and not dom.startswith(_WILDCARD_PREFIX):
            if dom not in self._visited:
                self._visited.append(dom)
        self._persist()
        return dom

    def evaluate(self, url: Any, allowed_domains: Any = None,
                 record: bool = True) -> Dict[str, Any]:
        """Return an ALLOW / HARD_PAUSE / BLOCK decision for a URL."""
        info = parse_url(url)
        base = {
            "url": safe_url(info["raw"]),
            "scheme": info["scheme"],
            "host": info["host"],
            "profile_name": self.profile_name,
        }
        if info["allowed_about"]:
            base.update({
                "decision": "ALLOW",
                "allowed": True,
                "code": "ABOUT_BLANK",
                "reason": "about:blank is always allowed",
            })
            return base
        if info["error"] == "blocked scheme":
            base.update({
                "decision": "BLOCK",
                "allowed": False,
                "code": "BLOCKED_SCHEME",
                "reason": "blocked scheme: %s" % (info["scheme"] or "none"),
            })
            return base
        if info["error"]:
            base.update({
                "decision": "BLOCK",
                "allowed": False,
                "code": "INVALID_URL" if info["error"] != "empty url" else "EMPTY_URL",
                "reason": info["error"],
            })
            return base

        host = info["host"]
        extra = normalize_domain_list(allowed_domains)
        effective = list(self._allowed)
        for dom in extra:
            if dom not in effective:
                effective.append(dom)
        if is_allowlisted(host, effective):
            if record:
                self.record_visit(host)
            base.update({
                "decision": "ALLOW",
                "allowed": True,
                "code": "ALLOWLISTED",
                "reason": "host matches allowlist",
            })
            return base
        if host in self._visited:
            base.update({
                "decision": "ALLOW",
                "allowed": True,
                "code": "VISITED",
                "reason": "host already visited by this profile",
            })
            return base
        base.update({
            "decision": "HARD_PAUSE",
            "allowed": False,
            "code": "UNVISITED_DOMAIN",
            "reason": "unvisited domain requires human approval: %s" % host,
        })
        return base

    # Common aliases kept so callers can use either wording.
    check = evaluate
    check_url = evaluate

    def state(self) -> Dict[str, Any]:
        return {
            "profile_name": self.profile_name,
            "visited_domains": self.visited_domains,
            "allowed_domains": self.allowed_domains,
            "state_file": str(self.state_path),
        }
