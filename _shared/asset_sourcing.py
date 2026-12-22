#!/usr/bin/env python3
"""_shared/asset_sourcing.py - Step 5 smart visual routing + asset cache.

Decision order for every video visual request:

  Tier 0  Cache (``video_assets/cache_<hash>.<ext>``)     0 credits / 0 GPU
  Tier 1  Free web-AI via Credit_Ledger + Browser CP      1 credit only on pass
  Tier 2  Own GPU fallback: HF ZeroGPU -> Kaggle T4
  Tier 3  Stock media (``stock_media.py``)
  Tier 4  Procedural fallback (``procedural_fallback.py``)

The cache key is derived from normalized ``topic + style + aspect`` using
``make_cache_key`` so the Drive filename is always a safe ``cache_<hash>``
prefix inside the allowed ``video_assets`` subfolder (never arbitrary topic
text, never a new Drive folder).

Every candidate asset is validated with ``visual_check.py`` BEFORE it can be
accepted.  A web-AI generation consumes the site's Credit Ledger entry exactly
once, and only after validation passes; a corrupt result burns no credit and
writes no cache row.  Web-AI generation is bounded: a paused Control-Plane
(``CP_PAUSED`` / domain policy hard pause) or a site timeout fails fast to the
next available site or the next tier, never hanging the build.

All external effects are pluggable through a ``hooks`` dict so the mocked
test-suite (``test_video_step5.py``) can prove every branch without network,
GPU, browser, LLM or Drive calls.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import cp_ledger  # noqa: E402
import cp_ladder  # noqa: E402
import control_plane  # noqa: E402
import site_guidance  # noqa: E402
import visual_check  # noqa: E402

CACHE_SUBFOLDER = "video_assets"
DEFAULT_STYLE = "3D Pixar-style cinematic"
DEFAULT_ASPECT = "9:16"
DEFAULT_SITE_TIMEOUT_SEC = 90.0
DEFAULT_CP_REQUEST_TIMEOUT_SEC = 20.0
DEFAULT_ARTIFACT_WAIT_SEC = 25.0
DEFAULT_CALLBACK_TIMEOUT_SEC = 240.0
DEFAULT_HF_TIMEOUT_SEC = 360.0
DEFAULT_KAGGLE_TIMEOUT_SEC = 1100.0
DEFAULT_STOCK_TIMEOUT_SEC = 300.0
DEFAULT_PROCEDURAL_TIMEOUT_SEC = 300.0

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp")
VIDEO_EXTS = (".mp4", ".mov", ".m4v", ".webm", ".mkv")
ASSET_EXTS = IMAGE_EXTS + VIDEO_EXTS
MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".m4v": "video/x-m4v",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
}

SOURCING_CONTEXT_REL = (
    Path(".opencode") / "skills" / "video-studio" / "context" /
    "02_VIDEO_ASSET_SOURCING_CONTEXT.md")
SOURCING_PROMPT_REL = (
    Path(".opencode") / "skills" / "video-studio" / "system_prompts" /
    "02_VIDEO_ASSET_SOURCING_SYSTEM_PROMPT.md")


# ---------------------------------------------------------------------------
# Cache key + small helpers
# ---------------------------------------------------------------------------
def _normalize_part(value: Any) -> str:
    text = " ".join(str(value or "").replace("\r", " ").replace("\n", " ").split())
    return text.strip().lower()


def normalize_aspect(value: Any) -> str:
    raw = _normalize_part(value or DEFAULT_ASPECT).replace("x", ":").replace("/", ":")
    if raw in ("portrait", "vertical", "reels", "reel", "short"):
        return "9:16"
    if raw in ("landscape", "horizontal", "wide", "youtube"):
        return "16:9"
    if raw in ("9:16", "9:16 "):
        return "9:16"
    if raw == "16:9":
        return "16:9"
    return raw or DEFAULT_ASPECT


def make_cache_key(topic: Any, style: Any, aspect: Any) -> str:
    """Deterministic prefix-safe cache key ``cache_<16 hex>``.

    Normalizes whitespace/case/aspect so semantically identical requests hit
    the same cache row, then hashes the compact material so arbitrary topic
    text can never become a Drive filename or path fragment.
    """
    parts = [
        _normalize_part(topic),
        _normalize_part(style or DEFAULT_STYLE),
        normalize_aspect(aspect),
    ]
    material = json.dumps(parts, separators=(",", ":"), ensure_ascii=True)
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
    return "cache_" + digest


def asset_kind_from_path(path: Any) -> str:
    ext = Path(str(path or "")).suffix.lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    return ""


def _safe_cache_name(name: Any, key: str) -> bool:
    """True only for ``<key>.<ext>`` with no path separators/traversal."""
    text = str(name or "").strip()
    if not text or "/" in text or "\\" in text or ".." in text:
        return False
    if os.path.basename(text) != text:
        return False
    if not text.startswith(key + "."):
        return False
    ext = Path(text).suffix.lower()
    return ext in ASSET_EXTS


def _atomic_write_json(path: Any, obj: Any, mode: int = 0o600) -> None:
    if not path:
        return
    target = Path(str(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".asset_json_", dir=str(target.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, target)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _load_json(path: Any, default: Any = None) -> Any:
    try:
        with open(str(path), "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def _env_float(name: str, default: float) -> float:
    raw = str(os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
        return value if value > 0 else default
    except ValueError:
        return default


# ---------------------------------------------------------------------------
# Sourcing docs (02_VIDEO_ASSET_SOURCING_CONTEXT / SYSTEM_PROMPT)
# ---------------------------------------------------------------------------
def load_sourcing_prompts(work_dir: Optional[Any] = None) -> Dict[str, str]:
    """Load the two asset-sourcing reference docs for the web-AI driver."""
    roots: List[Path] = []
    if work_dir:
        roots.append(Path(str(work_dir)))
    workspace = str(os.environ.get("GITHUB_WORKSPACE") or "").strip()
    if workspace:
        roots.append(Path(workspace))
    roots.extend([HERE, HERE.parent, Path.cwd()])
    out = {"context": "", "system_prompt": ""}
    candidates = {
        "context": [SOURCING_CONTEXT_REL],
        "system_prompt": [SOURCING_PROMPT_REL],
    }
    for key, env_name in (("context", "ASSET_SOURCING_CONTEXT_FILE"),
                          ("system_prompt", "ASSET_SOURCING_PROMPT_FILE")):
        override = str(os.environ.get(env_name) or "").strip()
        if override:
            try:
                text = Path(override).read_text(encoding="utf-8").strip()
                if text:
                    out[key] = text
                    continue
            except OSError:
                pass
        for rel in candidates[key]:
            for root in roots:
                try:
                    path = root / rel
                    if path.is_file():
                        text = path.read_text(encoding="utf-8").strip()
                        if text:
                            out[key] = text
                            break
                except OSError:
                    continue
            if out[key]:
                break
    # The policy text is core behavior; keep a compact fallback when the
    # reference files are absent from a stripped runner work dir.
    if not out["context"]:
        out["context"] = (
            "Decision order: cache -> Credit Ledger -> free web AI via Browser "
            "Agent -> stock -> procedural. Validate with visual_check before "
            "accepting; login/CAPTCHA/payment wall = Tier-3 pause.")
    if not out["system_prompt"]:
        out["system_prompt"] = (
            "Source the requested visual at lowest cost; never bypass quota or "
            "resolve login/CAPTCHA yourself.")
    return out


# ---------------------------------------------------------------------------
# Default callback.sh-backed hooks
# ---------------------------------------------------------------------------
def _run_callback(args: List[str], timeout: float = DEFAULT_CALLBACK_TIMEOUT_SEC) -> Tuple[int, str, str]:
    candidates: List[Path] = []
    override = str(os.environ.get("ARTGEN_CALLBACK_SH") or os.environ.get("CALLBACK_SH") or "").strip()
    if override:
        candidates.append(Path(override))
    workspace = str(os.environ.get("GITHUB_WORKSPACE") or "").strip()
    if workspace:
        candidates.append(Path(workspace) / "_shared" / "callback.sh")
    candidates.extend([
        HERE / "callback.sh",
        ROOT / "_shared" / "callback.sh",
        Path.cwd() / "_shared" / "callback.sh",
    ])
    cb = next((path for path in candidates if path.is_file()), None)
    if cb is None:
        return 1, "", "callback.sh missing"
    env = dict(os.environ)
    env.pop("VERCEL_URL", None)
    try:
        proc = subprocess.run(
            ["bash", str(cb)] + list(args),
            cwd=str(cb.parent.parent),
            env=env, capture_output=True, text=True, timeout=timeout,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except Exception as exc:  # noqa: BLE001 - best effort, caller falls back
        return 1, "", "%s: %s" % (type(exc).__name__, str(exc)[:120])


def _callback_list_assets(subfolder: str, prefix: str = "") -> List[Dict[str, Any]]:
    rc, out, _err = _run_callback(["list_assets", subfolder, prefix], timeout=90.0)
    if rc != 0:
        return []
    try:
        data = json.loads((out or "").strip() or "[]")
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def _callback_download_asset(subfolder: str, remote: str, dest: str) -> bool:
    try:
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    except OSError:
        return False
    rc, _out, _err = _run_callback(
        ["download_chunked", subfolder, remote, dest], timeout=180.0)
    return rc == 0 and os.path.isfile(dest) and os.path.getsize(dest) > 0


def _callback_upload_asset(subfolder: str, path: str, remote: str) -> bool:
    if not os.path.isfile(path):
        return False
    ext = Path(path).suffix.lower()
    mime = MIME_TYPES.get(ext, "application/octet-stream")
    rc, _out, _err = _run_callback(
        ["upload_chunked", subfolder, path, remote, mime],
        timeout=DEFAULT_CALLBACK_TIMEOUT_SEC)
    return rc == 0


# ---------------------------------------------------------------------------
# Default web-AI Control-Plane driver (control_plane.py + cp_ladder.py)
# ---------------------------------------------------------------------------
def _cp_base_url() -> str:
    return str(os.environ.get("CP_URL") or os.environ.get("CONTROL_PLANE_URL")
               or "http://127.0.0.1:6081").rstrip("/")


def _cp_token() -> str:
    try:
        return control_plane.load_token()
    except Exception:
        return ""


def _cp_request(path: str, payload: Optional[Dict[str, Any]] = None,
                timeout: float = DEFAULT_CP_REQUEST_TIMEOUT_SEC) -> Tuple[int, Dict[str, Any]]:
    """Bounded loopback request to control_plane.py. Never hangs."""
    url = _cp_base_url() + path
    headers = {"Accept": "application/json"}
    token = _cp_token()
    if token:
        headers[control_plane.AUDIT_HEADER] = token
    data = None
    method = "GET"
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
        method = "POST"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=max(0.2, float(timeout))) as resp:
            status = int(getattr(resp, "status", 200))
            raw = resp.read(2_000_000)
    except urllib.error.HTTPError as exc:
        status = int(exc.code or 0)
        try:
            raw = exc.read(2_000_000)
        except Exception:
            raw = b""
    except Exception as exc:  # timeout / connection refused / DNS
        return 0, {"status": "error", "error": "cp_unreachable",
                   "detail": type(exc).__name__}
    try:
        body = json.loads((raw or b"{}").decode("utf-8", "replace"))
    except Exception:
        body = {"status": "error", "error": "invalid_json"}
    if not isinstance(body, dict):
        body = {"status": "error", "error": "invalid_json"}
    return status, body


def _classify_cp_failure(status: int, body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Return a fail-fast result for blocked/paused/error CP responses."""
    if not isinstance(body, dict):
        body = {}
    code = str(body.get("code") or body.get("error") or "").strip()
    decision = str(body.get("decision") or "").strip().upper()
    paused = bool(body.get("paused")) or str(body.get("status") or "").lower() in ("paused", "hard_pause")
    if status == 0:
        return {"ok": False, "code": "CP_UNAVAILABLE", "paused": True,
                "reason": str(body.get("detail") or "cp_unreachable")[:120]}
    if status == 423 or code == "CP_PAUSED" or (status in (403, 409) and paused):
        return {"ok": False, "code": "CP_PAUSED", "paused": True,
                "reason": str(body.get("pause_reason") or body.get("reason") or code or "CP_PAUSED")[:160],
                "paused_by": str(body.get("paused_by") or "")[:40],
                "detail": code[:80]}
    if status == 401:
        return {"ok": False, "code": "CP_UNAUTHORIZED", "reason": "cp_unauthorized"}
    if status == 403 or decision in ("BLOCK", "HARD_PAUSE"):
        return {"ok": False, "code": "CP_BLOCKED",
                "reason": str(body.get("reason") or code or decision or "blocked")[:160],
                "detail": code[:80]}
    if status != 200:
        return {"ok": False, "code": code or ("CP_HTTP_%d" % status),
                "reason": str(body.get("reason") or body.get("error") or code)[:160]}
    if body.get("ok") is False or str(body.get("status") or "").lower() in ("error", "paused", "hard_pause", "blocked"):
        return {"ok": False, "code": code or "CP_ACTION_FAILED",
                "reason": str(body.get("reason") or body.get("error") or code)[:160],
                "paused": paused}
    return None


def _site_base_url(site: str, guidance: Dict[str, Any]) -> str:
    raw = str((guidance or {}).get("base_url") or "").strip()
    if raw:
        return raw
    key = re.sub(r"[^A-Za-z0-9]+", "_", str(site or "").strip()).strip("_").upper()
    if key:
        raw = str(os.environ.get("WEB_AI_SITE_URL_" + key) or "").strip()
    if not raw:
        raw = str(os.environ.get("WEB_AI_BASE_URL") or "").strip()
    if not raw:
        name = str(site or "").strip()
        if "." in name and "://" not in name:
            raw = "https://" + name + "/"
    return raw


def _snapshot_downloads(dirs: List[Path]) -> Dict[str, Tuple[int, int]]:
    found: Dict[str, Tuple[int, int]] = {}
    for directory in dirs:
        try:
            if not directory.is_dir():
                continue
            for item in directory.iterdir():
                if not item.is_file():
                    continue
                try:
                    st = item.stat()
                except OSError:
                    continue
                found[str(item)] = (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            continue
    return found


def _find_new_artifact(dirs: List[Path], before: Dict[str, Tuple[int, int]]) -> str:
    newest = ""
    newest_mtime = -1
    for directory in dirs:
        try:
            if not directory.is_dir():
                continue
            for item in directory.iterdir():
                if not item.is_file():
                    continue
                if item.name.endswith(".crdownload") or item.name.endswith(".part"):
                    continue
                if asset_kind_from_path(item.name) == "":
                    continue
                try:
                    st = item.stat()
                except OSError:
                    continue
                marker = (int(st.st_mtime_ns), int(st.st_size))
                if before.get(str(item)) == marker:
                    continue
                if int(st.st_mtime_ns) > newest_mtime:
                    newest_mtime = int(st.st_mtime_ns)
                    newest = str(item)
        except OSError:
            continue
    return newest


def default_cp_generate(site: str, request: Dict[str, Any]) -> Dict[str, Any]:
    """Drive one site through the loopback Control-Plane + action ladder.

    Every HTTP call has a timeout and the whole site has an outer deadline.
    ``CP_PAUSED`` (or any domain-policy hard pause) and timeouts return
    immediately so the router can move to the next site/fallback tier without
    consuming credit.
    """
    timeout = float(request.get("timeout_sec") or _env_float(
        "WEB_AI_SITE_TIMEOUT_SEC", DEFAULT_SITE_TIMEOUT_SEC))
    deadline = time.monotonic() + max(0.5, timeout)
    per_request = _env_float("ASSET_CP_TIMEOUT_SEC", DEFAULT_CP_REQUEST_TIMEOUT_SEC)
    artifact_wait = _env_float("WEB_AI_ARTIFACT_WAIT_SEC", DEFAULT_ARTIFACT_WAIT_SEC)

    def remaining() -> float:
        return deadline - time.monotonic()

    def req_timeout() -> float:
        return max(0.2, min(per_request, remaining()))

    def timeout_result(stage: str) -> Dict[str, Any]:
        return {"ok": False, "code": "SITE_TIMEOUT", "reason": "timeout:%s" % stage}

    guidance = request.get("site_guidance")
    if not isinstance(guidance, dict):
        try:
            guidance = site_guidance.load_guidance(site)
        except Exception:
            guidance = {}
    base_url = _site_base_url(site, guidance)
    if not base_url:
        return {"ok": False, "code": "NO_SITE_URL", "reason": "no base_url/guidance url"}

    if remaining() <= 0:
        return timeout_result("start")
    status, state = _cp_request("/cp/state", None, timeout=req_timeout())
    if status == 0:
        return {"ok": False, "code": "CP_UNAVAILABLE", "paused": True,
                "reason": str(state.get("detail") or "cp_unreachable")[:120]}
    failure = _classify_cp_failure(status, state)
    if failure:
        if not failure.get("paused"):
            session = state.get("session") if isinstance(state.get("session"), dict) else {}
            if bool(session.get("paused")) or str(state.get("state") or "").startswith("PAUSED"):
                failure.update({"code": "CP_PAUSED", "paused": True})
        return failure
    if bool(state.get("paused")) or bool((state.get("session") or {}).get("paused")):
        return {"ok": False, "code": "CP_PAUSED", "paused": True,
                "reason": str((state.get("session") or {}).get("pause_reason") or "paused")[:160]}

    audit_dir = str(((state.get("audit") or {}).get("dir")) or "").strip()
    download_dirs: List[Path] = []
    if audit_dir:
        download_dirs.append(Path(audit_dir) / "downloads")
    override_dir = str(os.environ.get("WEB_AI_DOWNLOAD_DIR") or "").strip()
    if override_dir:
        download_dirs.append(Path(override_dir))
    if not download_dirs:
        try:
            base = Path(os.environ.get("BROWSER_AUDIT_BASE") or "/tmp")
            download_dirs.extend(sorted(base.glob("browser_audit_*"), reverse=True)[:4])
        except OSError:
            pass
    before = _snapshot_downloads(download_dirs)

    if remaining() <= 0:
        return timeout_result("before_navigate")
    status, body = _cp_request(
        "/cp/action",
        {"action": "navigate", "url": base_url, "site_name": site},
        timeout=req_timeout())
    failure = _classify_cp_failure(status, body)
    if failure:
        return failure

    prompt_text = str(request.get("prompt") or "").strip() or str(request.get("topic") or "").strip()
    intent_base = "Generate visual for video topic: %s" % str(request.get("topic") or "")[:120]
    ladder_steps = ("type", "click", "download")
    actions = []
    for stage in ladder_steps:
        if stage not in cp_ladder.LADDER_ACTIONS:
            continue
        if stage == "type":
            actions.append((stage, {"action": stage, "ladder": True, "site_name": site,
                                    "intent": intent_base, "text": prompt_text}))
        elif stage == "click":
            actions.append((stage, {"action": stage, "ladder": True, "site_name": site,
                                    "intent": "click generate image or clip"}))
        else:
            actions.append((stage, {"action": stage, "ladder": True, "site_name": site,
                                    "intent": "download generated result"}))
    for stage, payload in actions:
        if remaining() <= 0:
            return timeout_result(stage)
        status, body = _cp_request("/cp/action", payload, timeout=req_timeout())
        failure = _classify_cp_failure(status, body)
        if failure:
            return failure
        # A site may download asynchronously; look for the artifact before
        # burning the download-ladder action when it already landed.
        found = _find_new_artifact(download_dirs, before)
        if found:
            return {"ok": True, "path": found}
        if stage == "download" and remaining() > 0:
            wait_until = min(deadline, time.monotonic() + artifact_wait)
            while time.monotonic() < wait_until:
                found = _find_new_artifact(download_dirs, before)
                if found:
                    return {"ok": True, "path": found}
                time.sleep(0.25)
    found = _find_new_artifact(download_dirs, before)
    if found:
        return {"ok": True, "path": found}
    return {"ok": False, "code": "NO_ARTIFACT", "reason": "no generated asset downloaded"}


# ---------------------------------------------------------------------------
# Default GPU / stock / procedural hooks
# ---------------------------------------------------------------------------
def _script_path(work_dir: Optional[str], name: str) -> Optional[Path]:
    candidates: List[Path] = []
    if work_dir:
        candidates.append(Path(str(work_dir)) / name)
    candidates.append(HERE / name)
    for path in candidates:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


def _asset_dir(request: Dict[str, Any]) -> str:
    out_dir = str(request.get("out_dir") or "").strip()
    if not out_dir:
        work_dir = str(request.get("work_dir") or ".")
        out_dir = os.path.join(work_dir, "public")
    return os.path.join(out_dir, "assets")


def _existing_scene_assets(out_dir: Any, story: Dict[str, Any],
                           hooks: Optional[Dict[str, Any]]) -> Tuple[List[str], List[int]]:
    """Return (valid_paths, scene_indices) when every prompted scene is valid.

    Used for build_only/checkpoint restores: restored visuals already validated
    by visual_check must never be re-sourced from HF/Kaggle/stock/Drive.
    """
    scenes = story.get("scenes") if isinstance(story, dict) else None
    if not isinstance(scenes, list):
        return [], []
    prompt_indices = [
        index for index, scene in enumerate(scenes)
        if isinstance(scene, dict)
        and str(scene.get("visual_prompt") or "").strip()
    ]
    if not prompt_indices:
        return [], []
    out = Path(str(out_dir or "public"))
    work = out.parent
    assets_dir = out / "assets"
    valid_paths: List[str] = []
    valid_indices: List[int] = []
    for index in prompt_indices:
        scene = scenes[index]
        candidates: List[str] = []
        media = scene.get("media")
        if isinstance(media, dict):
            src = str(media.get("src") or "").strip().lstrip("/")
            if src:
                for base in (out, work, Path(".")):
                    full = os.path.abspath(str(base / src))
                    if os.path.isfile(full):
                        candidates.append(full)
                        break
        for name in ("hf_scene_%d.png" % index, "hf_scene_%d.mp4" % index):
            full = os.path.abspath(str(assets_dir / name))
            if os.path.isfile(full):
                candidates.append(full)
        found = ""
        for path in candidates:
            kind = asset_kind_from_path(path)
            if not kind:
                continue
            ok, _detail = _validate(path, kind, hooks)
            if ok:
                found = path
                break
        if not found:
            return [], []
        valid_paths.append(found)
        valid_indices.append(index)
    return valid_paths, valid_indices


def _discover_assets(assets_dir: str, prefixes: Tuple[str, ...]) -> List[str]:
    found: List[str] = []
    try:
        if not os.path.isdir(assets_dir):
            return found
        for name in sorted(os.listdir(assets_dir)):
            if not name.startswith(prefixes):
                continue
            if asset_kind_from_path(name) == "":
                continue
            full = os.path.join(assets_dir, name)
            if os.path.isfile(full) and os.path.getsize(full) > 0:
                found.append(full)
    except OSError:
        pass
    return found


def _run_build_script(request: Dict[str, Any], script_name: str, args: List[str],
                      log_path: str, timeout: float, env_extra: Dict[str, str]) -> bool:
    script = _script_path(request.get("work_dir"), script_name)
    if script is None:
        return False
    env = dict(os.environ)
    env.update(env_extra)
    env.pop("VERCEL_URL", None)
    cwd = str(request.get("work_dir") or script.parent)
    try:
        with open(log_path, "wb") as log_fh:
            proc = subprocess.run(
                [sys.executable, str(script)] + args,
                cwd=cwd, env=env, stdout=log_fh, stderr=subprocess.STDOUT,
                timeout=max(1.0, timeout),
            )
        return proc.returncode == 0
    except Exception:
        return False


def default_run_hf(request: Dict[str, Any]) -> Dict[str, Any]:
    assets = _asset_dir(request)
    story = str(request.get("storyboard_path") or "")
    if not story:
        story = os.path.join(str(request.get("out_dir") or "public"), "storyboard.json")
    ok = _run_build_script(
        request, "hf_visuals.py", [],
        "/tmp/hf_visuals.log",
        _env_float("HF_TIMEOUT_SEC", DEFAULT_HF_TIMEOUT_SEC),
        {"HF_OUT_DIR": assets, "HF_STORYBOARD": story,
         "FORMAT_IN": str(request.get("aspect") or DEFAULT_ASPECT)})
    outputs = _discover_assets(assets, ("hf_scene_",))
    return {"ok": ok and bool(outputs), "outputs": outputs,
            "code": "" if ok else "HF_RUN_FAILED"}


def default_run_kaggle(request: Dict[str, Any]) -> Dict[str, Any]:
    assets = _asset_dir(request)
    story = str(request.get("storyboard_path") or "")
    if not story:
        story = os.path.join(str(request.get("out_dir") or "public"), "storyboard.json")
    ok = _run_build_script(
        request, "kaggle_visuals.py", [],
        "/tmp/kaggle_visuals.log",
        _env_float("KAGGLE_TIMEOUT_SEC", DEFAULT_KAGGLE_TIMEOUT_SEC),
        {"KAGGLE_OUT_DIR": assets, "KAGGLE_STORYBOARD": story,
         "FORMAT_IN": str(request.get("aspect") or DEFAULT_ASPECT)})
    outputs = _discover_assets(assets, ("hf_scene_", "kaggle_3d"))
    return {"ok": bool(outputs), "outputs": outputs,
            "code": "" if ok else "KAGGLE_RUN_FAILED"}


def _storyboard_media_srcs(storyboard_path: str) -> List[str]:
    story = _load_json(storyboard_path, {})
    if not isinstance(story, dict):
        return []
    found: List[str] = []
    for scene in story.get("scenes") or []:
        if not isinstance(scene, dict):
            continue
        media = scene.get("media")
        if not isinstance(media, dict):
            continue
        src = str(media.get("src") or "").strip().lstrip("/")
        if src:
            found.append(src)
    return found


def default_run_stock(request: Dict[str, Any]) -> Dict[str, Any]:
    out_dir = str(request.get("out_dir") or "")
    if not out_dir:
        out_dir = os.path.join(str(request.get("work_dir") or "."), "public")
    story = str(request.get("storyboard_path") or os.path.join(out_dir, "storyboard.json"))
    before = set(_storyboard_media_srcs(story))
    _run_build_script(
        request, "stock_media.py",
        ["--storyboard", story, "--out-dir", out_dir,
         "--format", str(request.get("aspect") or DEFAULT_ASPECT)],
        "/tmp/stock_media.log",
        _env_float("STOCK_TIMEOUT_SEC", DEFAULT_STOCK_TIMEOUT_SEC), {})
    after = _storyboard_media_srcs(story)
    added = [src for src in after if src not in before]
    outputs = []
    for src in added:
        full = os.path.join(out_dir, src)
        if os.path.isfile(full) and asset_kind_from_path(full):
            outputs.append(full)
    return {"ok": bool(outputs), "outputs": outputs, "added_srcs": added,
            "storyboard_path": story, "out_dir": out_dir}


def default_run_procedural(request: Dict[str, Any]) -> Dict[str, Any]:
    assets = _asset_dir(request)
    out_path = os.path.join(assets, "proc_fallback.mp4")
    _run_build_script(
        request, "procedural_fallback.py",
        ["--out", out_path, "--format", str(request.get("aspect") or DEFAULT_ASPECT)],
        "/tmp/procedural_fallback.log",
        _env_float("PROCEDURAL_TIMEOUT_SEC", DEFAULT_PROCEDURAL_TIMEOUT_SEC), {})
    exists = os.path.isfile(out_path) and os.path.getsize(out_path) > 4096
    return {"ok": exists, "path": out_path if exists else ""}


# ---------------------------------------------------------------------------
# Hook resolution
# ---------------------------------------------------------------------------
def _resolve_hook(hooks: Optional[Dict[str, Any]], name: str) -> Callable[..., Any]:
    if isinstance(hooks, dict) and hooks.get(name) is not None:
        return hooks[name]
    defaults: Dict[str, Callable[..., Any]] = {
        "list_assets": _callback_list_assets,
        "download_asset": _callback_download_asset,
        "upload_asset": _callback_upload_asset,
        "get_ledger": cp_ledger.get_ledger,
        "pick_site": cp_ledger.pick_available_site,
        "consume_credit": cp_ledger.consume_credit,
        "validate_image": visual_check.check_image,
        "validate_video": visual_check.check_video,
        "generate_web_ai": default_cp_generate,
        "run_hf": default_run_hf,
        "run_kaggle": default_run_kaggle,
        "run_stock": default_run_stock,
        "run_procedural": default_run_procedural,
    }
    return defaults[name]


def _validate(path: str, kind: str, hooks: Optional[Dict[str, Any]]) -> Tuple[bool, str]:
    if not path or not os.path.isfile(path):
        return False, "missing"
    if kind == "image":
        fn = _resolve_hook(hooks, "validate_image")
    elif kind == "video":
        fn = _resolve_hook(hooks, "validate_video")
    else:
        return False, "unknown_kind"
    try:
        result = fn(path)
    except Exception as exc:  # noqa: BLE001 - validation failure is a reject
        return False, "validator_error:%s" % str(exc)[:80]
    if isinstance(result, tuple):
        ok = bool(result[0]) if result else False
        reason = str(result[1]) if len(result) > 1 else ""
        return ok, reason
    if isinstance(result, dict):
        return bool(result.get("ok")), str(result.get("reason") or "")
    return bool(result), ""


def _call_hook_with_timeout(fn: Callable[..., Any], args: Tuple[Any, ...],
                            timeout: float) -> Dict[str, Any]:
    """Run a hook in a daemon thread with a hard wall-clock timeout.

    A daemon thread cannot keep the process alive, so even a hung external
    driver cannot stall the video build past the per-site budget.
    """
    try:
        explicit = fn(*args)
        if isinstance(explicit, dict):
            return explicit
        return {"ok": bool(explicit), "path": str(explicit) if explicit else ""}
    except Exception as exc:  # noqa: BLE001
        code = "SITE_TIMEOUT" if isinstance(exc, TimeoutError) else "WEB_AI_ERROR"
        return {"ok": False, "code": code,
                "reason": "%s:%s" % (type(exc).__name__, str(exc)[:100])}


def _call_hook_bounded(fn: Callable[..., Any], args: Tuple[Any, ...],
                       timeout: float) -> Dict[str, Any]:
    if timeout is None or timeout <= 0:
        return _call_hook_with_timeout(fn, args, 1.0)
    box: Dict[str, Any] = {}

    def runner() -> None:
        try:
            box["result"] = _call_hook_with_timeout(fn, args, timeout)
        except BaseException as exc:  # noqa: BLE001
            box["result"] = {"ok": False, "code": "WEB_AI_ERROR",
                             "reason": "%s:%s" % (type(exc).__name__, str(exc)[:80])}

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        return {"ok": False, "code": "SITE_TIMEOUT",
                "reason": "hook_timeout:%.2fs" % float(timeout)}
    result = box.get("result")
    return result if isinstance(result, dict) else {"ok": False, "code": "WEB_AI_ERROR"}


# ---------------------------------------------------------------------------
# Provider output helpers
# ---------------------------------------------------------------------------
def _paths_from_result(result: Any) -> List[str]:
    paths: List[str] = []
    if isinstance(result, str):
        if result.strip():
            paths.append(result.strip())
    elif isinstance(result, list):
        for item in result:
            if isinstance(item, dict):
                candidate = item.get("path") or item.get("file") or item.get("src") or ""
            else:
                candidate = item
            if str(candidate or "").strip():
                paths.append(str(candidate).strip())
    elif isinstance(result, dict):
        for key in ("path", "asset_path", "file"):
            candidate = result.get(key)
            if str(candidate or "").strip():
                paths.append(str(candidate).strip())
        for key in ("outputs", "paths", "assets"):
            value = result.get(key)
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        candidate = item.get("path") or item.get("file") or item.get("src") or ""
                    else:
                        candidate = item
                    if str(candidate or "").strip():
                        paths.append(str(candidate).strip())
    deduped: List[str] = []
    for item in paths:
        if item not in deduped:
            deduped.append(item)
    return deduped


def _provider_failed(result: Any) -> Tuple[bool, str]:
    if isinstance(result, dict):
        if result.get("ok") is False:
            return True, str(result.get("code") or result.get("error") or result.get("reason") or "provider_failed")[:120]
        code = str(result.get("code") or "").strip()
        if code and str(result.get("ok") or "").lower() not in ("true", "1"):
            return True, code[:120]
    return False, ""


def _preferred_sites(request: Dict[str, Any], explicit: Optional[Any]) -> Optional[List[str]]:
    raw: Any = explicit
    if raw is None:
        raw = request.get("preferred_sites")
    if raw is None:
        raw = os.environ.get("WEB_AI_PREFERRED_SITES") or os.environ.get("ASSET_SOURCING_SITES") or ""
    if isinstance(raw, str):
        values = [part.strip() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, (list, tuple)):
        values = [str(part).strip() for part in raw if str(part).strip()]
    else:
        values = []
    return values or None


# ---------------------------------------------------------------------------
# Tier implementations
# ---------------------------------------------------------------------------
def _tier_cache(key: str, hooks: Optional[Dict[str, Any]],
                attempts: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    list_hook = _resolve_hook(hooks, "list_assets")
    download_hook = _resolve_hook(hooks, "download_asset")
    try:
        files = list_hook(CACHE_SUBFOLDER, key)
    except Exception as exc:  # noqa: BLE001 - cache outage falls through
        attempts.append({"tier": "cache", "ok": False, "code": "LIST_ERROR",
                         "reason": type(exc).__name__})
        return None
    if not isinstance(files, list):
        files = []
    candidates: List[str] = []
    for item in files:
        if isinstance(item, dict):
            name = str(item.get("name") or item.get("file_name") or "").strip()
        else:
            name = str(item or "").strip()
        if name and _safe_cache_name(name, key) and name not in candidates:
            candidates.append(name)
    if not candidates:
        attempts.append({"tier": "cache", "ok": False, "code": "CACHE_MISS"})
        return None
    # Prefer images (fast) before videos, deterministic name order.
    candidates.sort(key=lambda n: (0 if asset_kind_from_path(n) == "image" else 1, n))
    for name in candidates:
        kind = asset_kind_from_path(name)
        tmp_dir = tempfile.mkdtemp(prefix="asset_cache_")
        dest = os.path.join(tmp_dir, name)
        try:
            downloaded = bool(download_hook(CACHE_SUBFOLDER, name, dest))
        except Exception as exc:  # noqa: BLE001
            downloaded = False
            reason = type(exc).__name__
        else:
            reason = ""
        if not downloaded or not os.path.isfile(dest):
            attempts.append({"tier": "cache", "ok": False, "code": "DOWNLOAD_FAILED",
                             "name": name, "reason": reason})
            shutil.rmtree(tmp_dir, ignore_errors=True)
            continue
        ok, detail = _validate(dest, kind, hooks)
        if not ok:
            attempts.append({"tier": "cache", "ok": False, "code": "VISUAL_CHECK_REJECT",
                             "name": name, "reason": detail[:120]})
            shutil.rmtree(tmp_dir, ignore_errors=True)
            continue
        attempts.append({"tier": "cache", "ok": True, "name": name, "kind": kind})
        return {"ok": True, "route": "cache", "path": dest, "asset_kind": kind,
                "cached": True, "remote_name": name, "detail": detail[:120]}
    return None


def _available_ledger_view(ledger: Dict[str, Any], tried: set) -> Dict[str, Any]:
    view = dict(ledger) if isinstance(ledger, dict) else {}
    sites = view.get("sites")
    if isinstance(sites, list):
        view["sites"] = [
            site for site in sites
            if isinstance(site, dict)
            and str(site.get("site_name") or "").strip().lower() not in tried
        ]
    return view


def _tier_web_ai(request: Dict[str, Any], key: str, hooks: Optional[Dict[str, Any]],
                 attempts: List[Dict[str, Any]], preferred: Optional[List[str]],
                 timeout_sec: Optional[float]) -> Optional[Dict[str, Any]]:
    get_ledger = _resolve_hook(hooks, "get_ledger")
    pick_site = _resolve_hook(hooks, "pick_site")
    consume_hook = _resolve_hook(hooks, "consume_credit")
    generate_hook = _resolve_hook(hooks, "generate_web_ai")
    upload_hook = _resolve_hook(hooks, "upload_asset")

    try:
        ledger = get_ledger()
    except Exception as exc:  # noqa: BLE001 - ledger outage -> fallback
        attempts.append({"tier": "web_ai", "ok": False, "code": "LEDGER_UNAVAILABLE",
                         "reason": "%s:%s" % (type(exc).__name__, str(exc)[:80])})
        return None
    if not isinstance(ledger, dict):
        attempts.append({"tier": "web_ai", "ok": False, "code": "LEDGER_INVALID"})
        return None
    sites = [s for s in (ledger.get("sites") or []) if isinstance(s, dict)]
    if not sites:
        attempts.append({"tier": "web_ai", "ok": False, "code": "NO_SITES"})
        return None

    docs = load_sourcing_prompts(request.get("work_dir"))
    tried = set()
    site_timeout = timeout_sec if timeout_sec is not None else _env_float(
        "WEB_AI_SITE_TIMEOUT_SEC", DEFAULT_SITE_TIMEOUT_SEC)
    max_attempts = max(1, len(sites))
    for _ in range(max_attempts):
        view = _available_ledger_view(ledger, tried)
        pref_for_call: Optional[List[str]] = None
        if preferred:
            pref_for_call = [p for p in preferred if p.lower() not in tried] or None
        try:
            site = pick_site(pref_for_call, view)
        except Exception as exc:  # noqa: BLE001
            attempts.append({"tier": "web_ai", "ok": False, "code": "PICK_ERROR",
                             "reason": type(exc).__name__})
            break
        if not site and pref_for_call:
            # Preferred list exhausted: still allow another available site.
            try:
                site = pick_site(None, view)
            except Exception:  # noqa: BLE001
                site = None
        if not site:
            break
        site = str(site).strip()
        if not site or site.lower() in tried:
            break
        tried.add(site.lower())

        # Defensive status guard even if a custom picker returns an unusable
        # row: EXHAUSTED / DISABLED sites are never attempted.
        row = next((s for s in sites
                    if str(s.get("site_name") or "").strip().lower() == site.lower()), None)
        status = str((row or {}).get("status") or "").strip().upper()
        if status in ("EXHAUSTED", "DISABLED"):
            attempts.append({"tier": "web_ai", "site": site, "ok": False,
                             "code": "SITE_" + status})
            continue

        try:
            guidance = site_guidance.load_guidance(site)
        except Exception:
            guidance = {}
        gen_request = {
            "site": site,
            "topic": request.get("topic") or "",
            "style": request.get("style") or DEFAULT_STYLE,
            "aspect": request.get("aspect") or DEFAULT_ASPECT,
            "prompt": request.get("prompt") or request.get("topic") or "",
            "cache_key": key,
            "work_dir": request.get("work_dir") or "",
            "out_dir": request.get("out_dir") or "",
            "storyboard_path": request.get("storyboard_path") or "",
            "timeout_sec": site_timeout,
            "sourcing_context": docs.get("context") or "",
            "sourcing_system_prompt": docs.get("system_prompt") or "",
            "site_guidance": guidance,
        }
        started = time.monotonic()
        result = _call_hook_bounded(generate_hook, (site, gen_request), site_timeout)
        elapsed = round(time.monotonic() - started, 3)
        entry: Dict[str, Any] = {"tier": "web_ai", "site": site, "elapsed": elapsed}
        if isinstance(result, str):
            result = {"ok": True, "path": result}
        if not isinstance(result, dict):
            result = {"ok": False, "code": "INVALID_RESULT"}
        failed, fail_code = _provider_failed(result)
        if failed:
            entry.update({"ok": False, "code": fail_code or "WEB_AI_FAILED",
                          "reason": str(result.get("reason") or "")[:160]})
            attempts.append(entry)
            # CP_PAUSED / timeout / site failure: fail fast, no credit used.
            if fail_code in ("CP_PAUSED", "CP_UNAVAILABLE", "CP_UNAUTHORIZED"):
                break
            continue
        paths = _paths_from_result(result)
        if not paths:
            entry.update({"ok": False, "code": "NO_PATH"})
            attempts.append(entry)
            continue
        path = paths[0]
        kind = str(result.get("kind") or asset_kind_from_path(path))
        if not kind or not os.path.isfile(path):
            entry.update({"ok": False, "code": "ASSET_MISSING"})
            attempts.append(entry)
            continue
        ok, detail = _validate(path, kind, hooks)
        if not ok:
            # Corrupt result is rejected BEFORE consuming credit or caching.
            entry.update({"ok": False, "code": "VISUAL_CHECK_REJECT",
                          "reason": detail[:120]})
            attempts.append(entry)
            continue
        try:
            allowed, info = consume_hook(site, 1)
        except Exception as exc:  # noqa: BLE001
            allowed, info = False, {"reason": "CONSUME_ERROR:%s" % type(exc).__name__}
        if not allowed:
            reason = ""
            if isinstance(info, dict):
                reason = str(info.get("reason") or info.get("error") or "")
            entry.update({"ok": False, "code": "CREDIT_DENIED", "reason": reason[:120]})
            attempts.append(entry)
            continue
        remote = key + Path(path).suffix.lower()
        uploaded = False
        try:
            uploaded = bool(upload_hook(CACHE_SUBFOLDER, path, remote))
        except Exception:  # noqa: BLE001 - cache upload is best effort
            uploaded = False
        entry.update({"ok": True, "route": "web_ai:" + site, "kind": kind,
                      "uploaded": uploaded, "remote": remote})
        attempts.append(entry)
        return {"ok": True, "route": "web_ai:" + site, "site": site,
                "path": path, "asset_kind": kind, "cached": False,
                "uploaded": uploaded, "detail": detail[:120]}
    return None


def _collect_valid_outputs(paths: List[str], hooks: Optional[Dict[str, Any]],
                           attempts: List[Dict[str, Any]], tier: str,
                           delete_invalid: bool = False) -> List[Tuple[str, str]]:
    valid: List[Tuple[str, str]] = []
    seen = set()
    for path in paths:
        if not path or path in seen:
            continue
        seen.add(path)
        kind = asset_kind_from_path(path)
        if not kind or not os.path.isfile(path):
            attempts.append({"tier": tier, "ok": False, "code": "ASSET_MISSING",
                             "path": os.path.basename(path)})
            continue
        if os.path.getsize(path) <= 0:
            attempts.append({"tier": tier, "ok": False, "code": "EMPTY",
                             "path": os.path.basename(path)})
            if delete_invalid:
                try:
                    os.unlink(path)
                except OSError:
                    pass
            continue
        ok, detail = _validate(path, kind, hooks)
        if not ok:
            attempts.append({"tier": tier, "ok": False, "code": "VISUAL_CHECK_REJECT",
                             "path": os.path.basename(path), "reason": detail[:120]})
            if delete_invalid:
                try:
                    os.unlink(path)
                except OSError:
                    pass
            continue
        valid.append((path, kind))
    return valid


def _tier_gpu(request: Dict[str, Any], key: str, hooks: Optional[Dict[str, Any]],
              attempts: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    upload_hook = _resolve_hook(hooks, "upload_asset")
    for tier_name, hook_name, route_name, default_prefixes in (
            ("hf_zerogpu", "run_hf", "hf_zerogpu", ("hf_scene_",)),
            ("kaggle_t4", "run_kaggle", "kaggle_t4", ("hf_scene_", "kaggle_3d"))):
        hook = _resolve_hook(hooks, hook_name)
        try:
            result = hook(request)
        except Exception as exc:  # noqa: BLE001
            attempts.append({"tier": route_name, "ok": False, "code": "RUNNER_ERROR",
                             "reason": "%s:%s" % (type(exc).__name__, str(exc)[:80])})
            continue
        if isinstance(result, str):
            result = {"ok": True, "path": result}
        if not isinstance(result, dict):
            attempts.append({"tier": route_name, "ok": False, "code": "INVALID_RESULT"})
            continue
        failed, fail_code = _provider_failed(result)
        paths = _paths_from_result(result)
        if failed and not paths:
            attempts.append({"tier": route_name, "ok": False,
                             "code": fail_code or "PROVIDER_FAILED",
                             "reason": str(result.get("reason") or "")[:160]})
            continue
        if not paths:
            paths = _discover_assets(_asset_dir(request), default_prefixes)
        valid = _collect_valid_outputs(paths, hooks, attempts, route_name,
                                       delete_invalid=True)
        if not valid:
            if not failed:
                attempts.append({"tier": route_name, "ok": False,
                                 "code": "NO_VALID_OUTPUTS"})
            continue
        first_path, first_kind = valid[0]
        if request.get("cache_write", True):
            remote = key + Path(first_path).suffix.lower()
            try:
                upload_hook(CACHE_SUBFOLDER, first_path, remote)
            except Exception:  # noqa: BLE001 - optional cache write
                pass
        attempts.append({"tier": route_name, "ok": True, "count": len(valid),
                         "route": route_name})
        return {"ok": True, "route": route_name, "path": first_path,
                "asset_kind": first_kind, "cached": False,
                "outputs": [p for p, _k in valid], "count": len(valid)}


def _tier_stock(request: Dict[str, Any], hooks: Optional[Dict[str, Any]],
                attempts: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    hook = _resolve_hook(hooks, "run_stock")
    try:
        result = hook(request)
    except Exception as exc:  # noqa: BLE001
        attempts.append({"tier": "stock", "ok": False, "code": "RUNNER_ERROR",
                         "reason": type(exc).__name__})
        return None
    if isinstance(result, str):
        result = {"ok": True, "path": result}
    if not isinstance(result, dict):
        attempts.append({"tier": "stock", "ok": False, "code": "INVALID_RESULT"})
        return None
    paths = _paths_from_result(result)
    if not paths and result.get("ok") is not False:
        paths = _discover_assets(_asset_dir(request), ("stock_",))
    failed, fail_code = _provider_failed(result)
    if failed and not paths:
        attempts.append({"tier": "stock", "ok": False,
                         "code": fail_code or "STOCK_FAILED"})
        return None
    valid = _collect_valid_outputs(paths, hooks, attempts, "stock",
                                   delete_invalid=False)
    if not valid:
        # Scrub any invalid stock media wiring so the assembler cannot pick it.
        if isinstance(result, dict) and result.get("storyboard_path"):
            _remove_media_paths(str(result.get("storyboard_path") or ""), paths, attempts,
                                str(result.get("out_dir") or ""))
        attempts.append({"tier": "stock", "ok": False, "code": "NO_VALID_OUTPUTS"})
        return None
    first_path, first_kind = valid[0]
    attempts.append({"tier": "stock", "ok": True, "count": len(valid), "route": "stock"})
    return {"ok": True, "route": "stock", "path": first_path,
            "asset_kind": first_kind, "cached": False,
            "outputs": [p for p, _k in valid], "count": len(valid)}


def _remove_media_paths(storyboard_path: str, paths: List[str],
                        attempts: List[Dict[str, Any]], out_dir: str) -> None:
    story = _load_json(storyboard_path, None)
    if not isinstance(story, dict) or not isinstance(story.get("scenes"), list):
        return
    bad_full = set(os.path.abspath(p) for p in paths)
    bad_src = set()
    for path in paths:
        abs_path = os.path.abspath(path)
        try:
            rel = os.path.relpath(abs_path, os.path.abspath(os.path.join(out_dir or "public")))
            if not rel.startswith(".."):
                bad_src.add(rel.replace(os.sep, "/"))
        except Exception:
            pass
        bad_src.add(os.path.basename(path))
    changed = False
    for scene in story["scenes"]:
        if not isinstance(scene, dict):
            continue
        media = scene.get("media")
        if not isinstance(media, dict):
            continue
        src = str(media.get("src") or "").strip().lstrip("/")
        full = os.path.abspath(os.path.join(out_dir or "public", src)) if src else ""
        if src in bad_src or full in bad_full:
            scene.pop("media", None)
            changed = True
    if changed:
        try:
            _atomic_write_json(storyboard_path, story)
            attempts.append({"tier": "stock", "ok": True, "code": "INVALID_MEDIA_SCRUBBED"})
        except Exception:
            pass


def _tier_procedural(request: Dict[str, Any], hooks: Optional[Dict[str, Any]],
                     attempts: List[Dict[str, Any]]) -> Dict[str, Any]:
    hook = _resolve_hook(hooks, "run_procedural")
    try:
        result = hook(request)
    except Exception as exc:  # noqa: BLE001 - last resort never fails the build
        attempts.append({"tier": "procedural", "ok": False, "code": "RUNNER_ERROR",
                         "reason": type(exc).__name__})
        result = {}
    if isinstance(result, str):
        result = {"ok": True, "path": result}
    paths = _paths_from_result(result)
    path = ""
    kind = ""
    for candidate in paths:
        ckind = asset_kind_from_path(candidate)
        if not ckind or not os.path.isfile(candidate):
            continue
        ok, detail = _validate(candidate, ckind, hooks)
        if ok:
            path, kind = candidate, ckind
            break
        attempts.append({"tier": "procedural", "ok": False,
                         "code": "VISUAL_CHECK_REJECT",
                         "path": os.path.basename(candidate), "reason": detail[:120]})
        # A broken procedural clip must never outrank the palette gradient.
        try:
            if "/assets/" in candidate.replace("\\", "/"):
                os.unlink(candidate)
        except OSError:
            pass
    attempts.append({"tier": "procedural", "ok": True, "route": "procedural",
                     "has_file": bool(path), "kind": kind})
    return {"ok": True, "route": "procedural", "path": path,
            "asset_kind": kind, "cached": False,
            "outputs": [path] if path else [], "count": 1}


# ---------------------------------------------------------------------------
# Public router API
# ---------------------------------------------------------------------------
def source_asset(
    *,
    topic: str = "",
    style: str = DEFAULT_STYLE,
    aspect: str = DEFAULT_ASPECT,
    prompt: str = "",
    work_dir: Optional[str] = None,
    out_dir: Optional[str] = None,
    storyboard_path: Optional[str] = None,
    preferred_sites: Optional[Any] = None,
    timeout_sec: Optional[float] = None,
    cache_write: bool = True,
    hooks: Optional[Dict[str, Any]] = None,
    cache_key: Optional[str] = None,
    reuse_existing: bool = False,
) -> Dict[str, Any]:
    """Run Tier 0 -> Tier 4 and return one routing result with telemetry."""
    topic_text = str(topic or "")
    style_text = str(style or DEFAULT_STYLE)
    aspect_norm = normalize_aspect(aspect)
    key = cache_key or make_cache_key(topic_text, style_text, aspect_norm)
    attempts: List[Dict[str, Any]] = []
    asset_sources: Dict[str, int] = {}
    cache_hits = 0
    web_ai_hits = 0

    if reuse_existing:
        out_path = (Path(str(out_dir)) if out_dir
                    else (Path(str(work_dir or ".")) / "public"))
        story_path = str(storyboard_path or "")
        if not story_path:
            story_path = str(out_path / "storyboard.json")
        story = _load_json(story_path, {})
        if isinstance(story, dict):
            valid_paths, valid_indices = _existing_scene_assets(out_path, story, hooks)
            if valid_paths:
                attempts.append({"tier": "checkpoint", "ok": True,
                                 "route": "checkpoint", "count": len(valid_paths)})
                found = {
                    "ok": True, "route": "checkpoint",
                    "path": valid_paths[0],
                    "asset_kind": asset_kind_from_path(valid_paths[0]),
                    "cached": False, "count": len(valid_paths),
                    "outputs": valid_paths,
                }
                result = {
                    "ok": True,
                    "route": "checkpoint",
                    "path": valid_paths[0],
                    "asset_kind": asset_kind_from_path(valid_paths[0]),
                    "cached": False,
                    "cache_key": key,
                    "cache_hits": 0,
                    "web_ai_hits": 0,
                    "gpu_route": "checkpoint",
                    "asset_sources": {"checkpoint": len(valid_paths)},
                    "attempts": attempts,
                    "style": style_text,
                    "aspect": aspect_norm,
                    "outputs": valid_paths,
                    "reused": True,
                    "reuse_count": len(valid_paths),
                    "reuse_scenes": valid_indices,
                }
                return result

    def finish(found: Dict[str, Any], tier_key: str) -> Dict[str, Any]:
        nonlocal cache_hits, web_ai_hits
        route = str(found.get("route") or tier_key)
        if route == "cache":
            cache_hits = 1
            asset_sources["cache"] = asset_sources.get("cache", 0) + 1
        elif route.startswith("web_ai:"):
            web_ai_hits = 1
            asset_sources["web_ai"] = asset_sources.get("web_ai", 0) + 1
        else:
            count = max(1, int(found.get("count") or 1))
            bucket = route if route in ("hf_zerogpu", "kaggle_t4", "stock", "procedural") else tier_key
            asset_sources[bucket] = asset_sources.get(bucket, 0) + count
        result: Dict[str, Any] = {
            "ok": True,
            "route": route,
            "path": str(found.get("path") or ""),
            "asset_kind": str(found.get("asset_kind") or ""),
            "cached": bool(found.get("cached")),
            "cache_key": key,
            "cache_hits": cache_hits,
            "web_ai_hits": web_ai_hits,
            "gpu_route": route,
            "asset_sources": dict(sorted(asset_sources.items())),
            "attempts": attempts,
            "style": style_text,
            "aspect": aspect_norm,
        }
        if found.get("remote_name"):
            result["remote_name"] = found["remote_name"]
        if found.get("site"):
            result["site"] = found["site"]
        if found.get("uploaded") is not None:
            result["uploaded"] = bool(found.get("uploaded"))
        if found.get("outputs"):
            result["outputs"] = list(found.get("outputs") or [])
        return result

    # Tier 0: cache hit is zero ledger / zero GPU.
    cached = _tier_cache(key, hooks, attempts)
    if cached:
        return finish(cached, "cache")

    request = {
        "topic": topic_text, "style": style_text, "aspect": aspect_norm,
        "prompt": str(prompt or "").strip() or topic_text,
        "cache_key": key,
        "work_dir": str(work_dir or ""),
        "out_dir": str(out_dir or ""),
        "storyboard_path": str(storyboard_path or ""),
        "preferred_sites": preferred_sites,
        "cache_write": bool(cache_write),
    }

    # Tier 1: free web-AI via Credit_Ledger + Browser Control-Plane.
    web = _tier_web_ai(request, key, hooks, attempts,
                       _preferred_sites(request, preferred_sites), timeout_sec)
    if web:
        return finish(web, "web_ai")

    # Tier 2: existing own-GPU fallbacks (HF ZeroGPU -> Kaggle T4).
    gpu = _tier_gpu(request, key, hooks, attempts)
    if gpu:
        return finish(gpu, "gpu")

    # Tier 3: stock media (validated).
    stock = _tier_stock(request, hooks, attempts)
    if stock:
        return finish(stock, "stock")

    # Tier 4: procedural fallback (always available as last resort).
    procedural = _tier_procedural(request, hooks, attempts)
    return finish(procedural, "procedural")


def _select_target_scene(story: Dict[str, Any]) -> Tuple[int, str]:
    scenes = story.get("scenes") if isinstance(story, dict) else None
    if not isinstance(scenes, list):
        return 0, ""
    fallback_index = 0
    for index, scene in enumerate(scenes):
        if not isinstance(scene, dict):
            continue
        prompt = str(scene.get("visual_prompt") or "").strip()
        if prompt:
            return index, prompt
    return fallback_index, ""


def update_diag(diag_path: Optional[Any], result: Dict[str, Any]) -> None:
    if not diag_path:
        return
    enabled = result.get("_update_diag", True)
    if not enabled:
        return
    path = str(diag_path)
    data = _load_json(path, {})
    if not isinstance(data, dict):
        data = {}
    route = str(result.get("gpu_route") or result.get("route") or "none")
    data["gpu_route"] = route
    data["gpu_route_final_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    data["cache_hits"] = int(result.get("cache_hits") or 0)
    data["web_ai_hits"] = int(result.get("web_ai_hits") or 0)
    sources = result.get("asset_sources")
    data["asset_sources"] = sources if isinstance(sources, dict) else {}
    data["asset_route"] = str(result.get("route") or "")
    data["asset_route_attempts"] = list(result.get("attempts") or [])[:30]
    try:
        _atomic_write_json(path, data, mode=0o644)
    except Exception:
        pass


def run_job(
    *,
    work_dir: str = ".",
    out_dir: Optional[str] = None,
    storyboard_path: Optional[str] = None,
    topic: str = "",
    style: str = DEFAULT_STYLE,
    aspect: str = DEFAULT_ASPECT,
    prompt: Optional[str] = None,
    preferred_sites: Optional[Any] = None,
    timeout_sec: Optional[float] = None,
    cache_write: bool = True,
    hooks: Optional[Dict[str, Any]] = None,
    diag_path: Optional[str] = None,
    result_json: Optional[str] = None,
    reuse_existing: bool = False,
) -> Dict[str, Any]:
    """Source the primary visual for a video build and wire it for assembly."""
    work = Path(str(work_dir or "."))
    out = Path(str(out_dir)) if out_dir else (work / "public")
    story_path = Path(str(storyboard_path)) if storyboard_path else (out / "storyboard.json")
    story = _load_json(story_path, {})
    if not isinstance(story, dict):
        story = {}
    target_index, scene_prompt = _select_target_scene(story)
    prompt_text = str(prompt if prompt is not None else scene_prompt).strip()
    if not prompt_text:
        prompt_text = ("3D Pixar-style cinematic still illustrating: %s" % str(topic or "")).strip()
    aspect_norm = normalize_aspect(aspect)
    style_text = str(style or DEFAULT_STYLE)

    result = source_asset(
        topic=topic, style=style_text, aspect=aspect_norm,
        prompt=prompt_text, work_dir=str(work), out_dir=str(out),
        storyboard_path=str(story_path), preferred_sites=preferred_sites,
        timeout_sec=timeout_sec, cache_write=cache_write, hooks=hooks,
        reuse_existing=reuse_existing,
    )
    result["storyboard_scene"] = target_index

    route = str(result.get("route") or "")
    source_path = str(result.get("path") or "")
    if route == "cache" or route.startswith("web_ai:"):
        kind = str(result.get("asset_kind") or asset_kind_from_path(source_path))
        if source_path and os.path.isfile(source_path) and kind:
            dest_dir = out / "assets"
            dest_dir.mkdir(parents=True, exist_ok=True)
            ext = Path(source_path).suffix.lower() or (".png" if kind == "image" else ".mp4")
            dest_name = "sourced_%s%s" % (result.get("cache_key") or make_cache_key(topic, style, aspect), ext)
            dest = dest_dir / dest_name
            try:
                if os.path.abspath(source_path) != os.path.abspath(str(dest)):
                    shutil.copyfile(source_path, str(dest))
                if story_path.is_file():
                    fresh = _load_json(story_path, story)
                    if isinstance(fresh, dict) and isinstance(fresh.get("scenes"), list):
                        scenes = fresh["scenes"]
                        idx = target_index if 0 <= target_index < len(scenes) else 0
                        if 0 <= idx < len(scenes) and isinstance(scenes[idx], dict):
                            scenes[idx]["media"] = {"type": kind, "src": "assets/" + dest_name}
                            if story_path.name == "storyboard.json" and route.startswith("web_ai:"):
                                fresh["sourced_asset"] = {
                                    "route": route, "file": "assets/" + dest_name,
                                    "cache_key": result.get("cache_key"),
                                }
                            _atomic_write_json(str(story_path), fresh, mode=0o644)
                            result["installed_path"] = str(dest)
                            result["installed_rel"] = "assets/" + dest_name
            except Exception as exc:  # noqa: BLE001 - wiring failure degrades softly
                result["install_error"] = "%s:%s" % (type(exc).__name__, str(exc)[:100])
    elif route in ("hf_zerogpu", "kaggle_t4", "checkpoint"):
        # Existing hf_scene_<i> / kaggle_3d.mp4 naming is already picked up
        # directly by video_assemble.py; no storyboard rewrite needed.
        if source_path:
            result["installed_path"] = source_path
    elif route == "stock":
        # stock_media.py already wired scene.media; record the valid path.
        if source_path:
            result["installed_path"] = source_path

    if diag_path:
        update_diag(diag_path, result)
    if result_json:
        try:
            _atomic_write_json(result_json, result, mode=0o644)
        except Exception as exc:
            result["result_json_error"] = "%s:%s" % (type(exc).__name__, str(exc)[:80])
    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _print_result(result: Dict[str, Any]) -> None:
    sources = json.dumps(result.get("asset_sources") or {},
                         sort_keys=True, separators=(",", ":"))
    print("ASSET_SOURCING_ROUTE=%s cache_hits=%d web_ai_hits=%d asset_sources=%s" % (
        result.get("route") or "none",
        int(result.get("cache_hits") or 0),
        int(result.get("web_ai_hits") or 0),
        sources))
    print("ASSET_SOURCING_GPU_ROUTE=%s" % (result.get("gpu_route") or result.get("route") or "none"))
    print("ASSET_SOURCING_OK=%d route=%s cached=%d path=%s installed=%s" % (
        1 if result.get("ok") else 0,
        result.get("gpu_route") or result.get("route") or "none",
        1 if result.get("cached") else 0,
        os.path.basename(str(result.get("path") or "")) or "-",
        os.path.basename(str(result.get("installed_path") or "")) or "-"))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Video Studio smart visual routing + cache")
    parser.add_argument("--topic", default=os.environ.get("TOPIC", ""))
    parser.add_argument("--style", default=os.environ.get("VISUAL_STYLE", DEFAULT_STYLE))
    parser.add_argument("--aspect", default=os.environ.get("FORMAT_IN", DEFAULT_ASPECT))
    parser.add_argument("--prompt", default=None)
    parser.add_argument("--work-dir", default=os.environ.get("WORKDIR", "."))
    parser.add_argument("--out-dir", default=None)
    parser.add_argument("--storyboard", default=None)
    parser.add_argument("--preferred-sites", default=None)
    parser.add_argument("--site-timeout-sec", type=float, default=None)
    parser.add_argument("--no-cache-write", action="store_true")
    parser.add_argument("--reuse-existing", action="store_true",
                        help="reuse valid restored/checkpoint scene visuals before sourcing")
    parser.add_argument("--result-json", default=None)
    parser.add_argument("--diag", default=os.environ.get("ARTGEN_DIAG_PATH") or None)
    parser.add_argument("--print-key", action="store_true")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if raw_args and raw_args[0] == "key":
        key_parser = argparse.ArgumentParser(description="Print asset cache key")
        key_parser.add_argument("--topic", default="")
        key_parser.add_argument("--style", default=DEFAULT_STYLE)
        key_parser.add_argument("--aspect", default=DEFAULT_ASPECT)
        args = key_parser.parse_args(raw_args[1:])
        print(make_cache_key(args.topic, args.style, args.aspect))
        return 0
    parser = _build_parser()
    args = parser.parse_args(raw_args)
    style = args.style or os.environ.get("VISUAL_STYLE") or DEFAULT_STYLE
    aspect = normalize_aspect(args.aspect or os.environ.get("FORMAT_IN") or DEFAULT_ASPECT)
    if args.print_key:
        print(make_cache_key(args.topic, style, aspect))
        return 0
    preferred = None
    if args.preferred_sites:
        preferred = [part.strip() for part in str(args.preferred_sites).split(",") if part.strip()]
    try:
        result = run_job(
            work_dir=args.work_dir, out_dir=args.out_dir,
            storyboard_path=args.storyboard, topic=args.topic,
            style=style, aspect=aspect, prompt=args.prompt,
            preferred_sites=preferred, timeout_sec=args.site_timeout_sec,
            cache_write=not args.no_cache_write, diag_path=args.diag,
            result_json=args.result_json, reuse_existing=args.reuse_existing,
        )
    except Exception as exc:  # noqa: BLE001 - caller keeps deterministic fallback
        print("ASSET_SOURCING_ERROR=%s:%s" % (type(exc).__name__, str(exc)[:160]),
              file=sys.stderr)
        return 1
    _print_result(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
