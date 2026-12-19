#!/usr/bin/env python3
"""_shared/site_guidance.py — runtime per-site guidance for the ladder.

Guidance is split into two layers:
  * static templates shipped in ``.opencode/skills/browser-agent/context/sites/``
    (read-only defaults / examples), and
  * runtime per-profile JSON under ``<profile_dir>/site_guidance/<site>.json``
    (0600, atomic) learned by the Tier-2/Tier-3 ladder.

The runtime directory lives inside the Chrome profile (``/tmp/chrome-profile``)
so the encrypted profile save/restore already persists it across runs. Only
bounded, secret-free facts are stored (selectors, short failure notes,
timestamps, counters) — never raw DOM text, screenshots or credentials.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
TEMPLATE_DIR = ROOT / ".opencode" / "skills" / "browser-agent" / "context" / "sites"
DEFAULT_PROFILE_DIR = "/tmp/chrome-profile"

SITE_KEY_RE = re.compile(r"[^a-z0-9._-]+")
SELECTOR_MAX = 200
LIST_MAX = 20
NOTE_MAX = 300


def sanitize_site_name(value: Any) -> str:
    """Normalize a hostname / site key to a bounded filesystem-safe token."""
    raw = str(value or "").strip().lower()
    if not raw:
        return "default"
    if "://" in raw:
        try:
            raw = (urlsplit(raw).hostname or "")
        except ValueError:
            raw = ""
    else:
        raw = raw.split("/")[0].split("?")[0].split("#")[0]
        if raw.count(":") == 1:
            raw = raw.split(":", 1)[0]
    raw = raw.strip().strip(".")
    key = SITE_KEY_RE.sub("_", raw).strip("._-")
    key = key[:120]
    return key or "default"


def profile_dir(profile_dir_arg: Optional[Any] = None) -> Path:
    raw = profile_dir_arg or os.environ.get("BROWSER_PROFILE_DIR") or DEFAULT_PROFILE_DIR
    return Path(str(raw))


def runtime_dir(profile_dir_arg: Optional[Any] = None) -> Path:
    override = str(os.environ.get("SITE_GUIDANCE_DIR") or "").strip()
    if override:
        return Path(override)
    return profile_dir(profile_dir_arg) / "site_guidance"


def guidance_path(site: Any, profile_dir_arg: Optional[Any] = None) -> Path:
    return runtime_dir(profile_dir_arg) / (sanitize_site_name(site) + ".json")


def template_path(site: Any) -> Path:
    return TEMPLATE_DIR / (sanitize_site_name(site) + ".json")


def _clean_selector(value: Any) -> str:
    text = " ".join(str(value or "").replace("\r", " ").replace("\n", " ").split())
    text = text.strip().strip('"\'`')[:SELECTOR_MAX]
    if not text:
        return ""
    lowered = text.lower()
    if lowered.startswith(("javascript:", "data:", "file:", "chrome:")):
        return ""
    return text


def _bounded_str(value: Any, limit: int = NOTE_MAX) -> str:
    text = " ".join(str(value or "").replace("\r", " ").replace("\n", " ").split())
    return text[:limit]


def _bounded_list(value: Any, limit: int = LIST_MAX, item_limit: int = NOTE_MAX) -> List[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    out: List[str] = []
    for item in value:
        text = _bounded_str(item, item_limit)
        if text and text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def _bounded_selector_list(value: Any) -> List[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    out: List[str] = []
    for item in value:
        sel = _clean_selector(item)
        if sel and sel not in out:
            out.append(sel)
        if len(out) >= 10:
            break
    return out


def _int(value: Any) -> int:
    try:
        n = int(float(value))
    except Exception:
        return 0
    return max(0, min(n, 1000000))


def empty_guidance(site: Any = "") -> Dict[str, Any]:
    return {
        "schema_version": 1,
        "site_name": sanitize_site_name(site),
        "category": "",
        "base_url": "",
        "requires_login": False,
        "last_verified_date": "",
        "selectors": {
            "prompt_input": "",
            "generate_button": "",
            "result_output": "",
            "download_button": "",
        },
        "action_selectors": {
            "click": [],
            "type": [],
            "submit": [],
            "download": [],
        },
        "typical_flow": [],
        "sensitive_actions": [],
        "sensitive_intents": [],
        "sensitive_selectors": [],
        "rate_limit_notes": {
            "free_tier_limit": "",
            "reset_cadence": "",
            "throttling_behavior": "",
        },
        "known_failure_patterns": [],
        "fallback_notes": [],
        "stats": {
            "tier1_hits": 0,
            "tier2_hits": 0,
            "tier3_hits": 0,
            "updates": 0,
            "last_updated_at": "",
        },
    }


def _merge_into(base: Dict[str, Any], raw: Any) -> Dict[str, Any]:
    """Overlay arbitrary guidance JSON onto base with strict bounds."""
    if not isinstance(raw, dict):
        return base
    out = json.loads(json.dumps(base))
    for key in ("category", "base_url"):
        if key in raw:
            out[key] = _bounded_str(raw.get(key), 300)
    if "requires_login" in raw:
        val = raw.get("requires_login")
        out["requires_login"] = bool(val) if isinstance(val, bool) else str(val).strip().lower() in ("1", "true", "yes")
    if "last_verified_date" in raw:
        out["last_verified_date"] = _bounded_str(raw.get("last_verified_date"), 40)

    selectors = raw.get("selectors")
    if isinstance(selectors, dict):
        for key in out["selectors"]:
            if key in selectors:
                out["selectors"][key] = _clean_selector(selectors.get(key))
        # Also accept human-template table keys if present.
        aliases = {
            "prompt_input": ("prompt input", "prompt_input"),
            "generate_button": ("generate button", "generate_button"),
            "result_output": ("result/output element", "result_output"),
            "download_button": ("download button", "download_button"),
        }
        for field, names in aliases.items():
            for nm in names:
                if nm in raw and not out["selectors"].get(field):
                    out["selectors"][field] = _clean_selector(raw.get(nm))

    action_selectors = raw.get("action_selectors")
    if isinstance(action_selectors, dict):
        for key in out["action_selectors"]:
            if key in action_selectors:
                out["action_selectors"][key] = _bounded_selector_list(action_selectors.get(key))

    if "typical_flow" in raw:
        out["typical_flow"] = _bounded_list(raw.get("typical_flow"), 20, 200)
    if "sensitive_actions" in raw:
        out["sensitive_actions"] = [
            item.lower() for item in _bounded_list(raw.get("sensitive_actions"), 20, 40)
        ]
    if "sensitive_intents" in raw:
        out["sensitive_intents"] = [
            item.lower() for item in _bounded_list(raw.get("sensitive_intents"), 20, 120)
        ]
    if "sensitive_selectors" in raw:
        out["sensitive_selectors"] = _bounded_selector_list(
            raw.get("sensitive_selectors"))
        # Keep guidance-tagged sensitive selectors in lower-case for matching.
        out["sensitive_selectors"] = [s.lower() for s in out["sensitive_selectors"]]
    if "sensitive" in raw:
        out["sensitive"] = _bounded_list(raw.get("sensitive"), 20, 120)
    if "requires_approval" in raw:
        val = raw.get("requires_approval")
        out["requires_approval"] = bool(val) if isinstance(val, bool) else str(val).strip().lower() in ("1", "true", "yes")
    if "known_failure_patterns" in raw:
        out["known_failure_patterns"] = _bounded_list(raw.get("known_failure_patterns"), LIST_MAX, NOTE_MAX)
    if "fallback_notes" in raw:
        out["fallback_notes"] = _bounded_list(raw.get("fallback_notes"), LIST_MAX, NOTE_MAX)
    notes = raw.get("rate_limit_notes")
    if isinstance(notes, dict):
        for key in out["rate_limit_notes"]:
            if key in notes:
                out["rate_limit_notes"][key] = _bounded_str(notes.get(key), NOTE_MAX)
    stats = raw.get("stats")
    if isinstance(stats, dict):
        for key in ("tier1_hits", "tier2_hits", "tier3_hits", "updates"):
            if key in stats:
                out["stats"][key] = _int(stats.get(key))
        if stats.get("last_updated_at"):
            out["stats"]["last_updated_at"] = _bounded_str(stats.get("last_updated_at"), 40)
    return out


def load_guidance(site: Any, profile_dir_arg: Optional[Any] = None) -> Dict[str, Any]:
    """Load static template (if any) overlaid by the runtime profile file."""
    key = sanitize_site_name(site)
    guidance = empty_guidance(key)
    tp = template_path(key)
    try:
        if tp.is_file():
            guidance = _merge_into(guidance, json.loads(tp.read_text(encoding="utf-8")))
    except Exception:
        pass
    rp = guidance_path(key, profile_dir_arg)
    try:
        if rp.is_file():
            guidance = _merge_into(guidance, json.loads(rp.read_text(encoding="utf-8")))
    except Exception:
        pass
    guidance["site_name"] = key
    guidance["schema_version"] = 1
    return guidance


def save_guidance(site: Any, guidance: Dict[str, Any],
                  profile_dir_arg: Optional[Any] = None) -> Path:
    """Atomically persist bounded runtime guidance (0600 in a 0700 dir)."""
    key = sanitize_site_name(site)
    normalized = _merge_into(empty_guidance(key), guidance or {})
    normalized["site_name"] = key
    normalized["schema_version"] = 1
    path = guidance_path(key, profile_dir_arg)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(prefix=".guidance_", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(normalized, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def candidates_for_action(guidance: Dict[str, Any], action: Any,
                          intent: Any = "") -> List[str]:
    """Return ordered Tier-1 selector candidates from guidance for an action."""
    act = str(action or "").strip().lower()
    intent_text = str(intent or "").strip().lower()
    selectors = guidance.get("selectors") if isinstance(guidance, dict) else {}
    selectors = selectors if isinstance(selectors, dict) else {}
    action_selectors = guidance.get("action_selectors") if isinstance(guidance, dict) else {}
    action_selectors = action_selectors if isinstance(action_selectors, dict) else {}

    out: List[str] = []

    def add(value: Any) -> None:
        sel = _clean_selector(value)
        if sel and sel not in out and len(out) < 10:
            out.append(sel)

    for sel in action_selectors.get(act, []) or []:
        add(sel)

    hinted = ""
    if act == "type":
        hinted = selectors.get("prompt_input") or ""
    elif act in ("click", "submit"):
        if any(word in intent_text for word in ("download", "save", "export")):
            hinted = selectors.get("download_button") or ""
        elif any(word in intent_text for word in ("result", "output", "preview")):
            hinted = selectors.get("result_output") or ""
        else:
            hinted = selectors.get("generate_button") or selectors.get("prompt_input") or ""
    elif act == "download":
        hinted = selectors.get("download_button") or ""
    elif act == "read_dom":
        hinted = selectors.get("result_output") or ""
    add(hinted)

    # Add other known static selectors as secondary candidates for click-like
    # actions (never invent new ones here).
    if act in ("click", "submit", "download"):
        for field in ("generate_button", "download_button", "result_output", "prompt_input"):
            add(selectors.get(field) or "")
    elif act == "type":
        for field in ("prompt_input", "generate_button"):
            add(selectors.get(field) or "")
    return out


def _selector_field_for(action: str, intent: str) -> Tuple[str, str]:
    if action == "type":
        return "selectors", "prompt_input"
    if action in ("click", "submit"):
        low = intent.lower()
        if any(w in low for w in ("download", "save", "export")):
            return "selectors", "download_button"
        if any(w in low for w in ("result", "output", "preview")):
            return "selectors", "result_output"
        return "selectors", "generate_button"
    if action == "download":
        return "selectors", "download_button"
    if action == "read_dom":
        return "selectors", "result_output"
    return "", ""


def record_fallback(site: Any, action: Any, intent: Any, tier: int,
                    selector: Any = "", failure_reason: Any = "",
                    profile_dir_arg: Optional[Any] = None,
                    success: bool = True) -> Dict[str, Any]:
    """Learn from a Tier-2/Tier-3 attempt; returns updated guidance + metadata."""
    key = sanitize_site_name(site)
    act = _bounded_str(action, 40).lower() or "action"
    intent_text = _bounded_str(intent, 120)
    tier_num = max(1, min(3, _int(tier)))
    sel = _clean_selector(selector)
    reason = _bounded_str(failure_reason, 160)
    guidance = load_guidance(key, profile_dir_arg)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    if sel and success:
        lst = guidance["action_selectors"].setdefault(act, [])
        if sel in lst:
            lst.remove(sel)
        lst.insert(0, sel)
        guidance["action_selectors"][act] = lst[:10]
        bucket, field = _selector_field_for(act, intent_text)
        if bucket == "selectors" and field:
            guidance["selectors"][field] = sel
        note = ("tier%d learned %s selector for %s%s%s" % (
            tier_num, act, key,
            (" intent=" + intent_text) if intent_text else "",
            (" (" + reason + ")") if reason else "")).strip()
    else:
        note = ("tier%d failed for %s action=%s%s%s%s" % (
            tier_num, key, act,
            (" intent=" + intent_text) if intent_text else "",
            (" selector=" + sel) if sel else "",
            (" (" + reason + ")") if reason else "")).strip()
    if note:
        patterns = guidance["known_failure_patterns"]
        patterns.insert(0, _bounded_str(note, NOTE_MAX))
        guidance["known_failure_patterns"] = patterns[:LIST_MAX]

    stats = guidance["stats"]
    if tier_num == 2 and sel and success:
        stats["tier2_hits"] = _int(stats.get("tier2_hits")) + 1
    elif tier_num == 3 and sel and success:
        stats["tier3_hits"] = _int(stats.get("tier3_hits")) + 1
    stats["updates"] = _int(stats.get("updates")) + 1
    stats["last_updated_at"] = now
    guidance["last_verified_date"] = now[:10]

    try:
        save_guidance(key, guidance, profile_dir_arg)
    except Exception:
        return {"updated": False, "site_name": key, "label": "",
                "guidance": guidance}
    label = "%s/%s" % (key, act)
    return {"updated": True, "site_name": key, "label": label,
            "guidance": guidance}


def action_sensitivity_detail(action: Any, intent: Any = "", selector: Any = "",
                              url: Any = "", site_guidance: Any = None,
                              requires_approval: bool = False) -> Dict[str, Any]:
    """Step 7: classify sensitivity using site guidance tags as well as the
    static policy in domain_policy.py. Kept as a local import so neither
    module imports the other at load time."""
    from domain_policy import action_sensitivity_detail as _detail
    return _detail(action, intent, selector, url, site_guidance or {},
                   requires_approval)


def classify_action_sensitivity(action: Any, intent: Any = "", selector: Any = "",
                                url: Any = "", site_guidance: Any = None,
                                requires_approval: bool = False) -> bool:
    """Step 7: True when a co-pilot action needs a human-approved proposal."""
    return bool(action_sensitivity_detail(
        action, intent, selector, url, site_guidance, requires_approval
    ).get("sensitive"))


# Small CLI for diagnostics / manual seed verification.
def _main(argv: Optional[List[str]] = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="ARTGEN site guidance store")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_show = sub.add_parser("show")
    p_show.add_argument("site")
    p_show.add_argument("--profile-dir", default=None)
    p_path = sub.add_parser("path")
    p_path.add_argument("site")
    p_path.add_argument("--profile-dir", default=None)
    args = parser.parse_args(argv)
    if args.cmd == "show":
        print(json.dumps(load_guidance(args.site, args.profile_dir),
                         indent=2, sort_keys=True))
        return 0
    print(str(guidance_path(args.site, args.profile_dir)))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
