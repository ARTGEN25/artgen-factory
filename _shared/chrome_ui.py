#!/usr/bin/env python3
"""_shared/chrome_ui.py - decoupled Chrome CDP screencast stream server.

One process replaces the old x11vnc + noVNC + websockify stack:

    Chrome (CDP :9222) --screencast--> chrome_ui.py (:6080) --WS/JPEG--> any UI

The stream is deliberately dumb and portable: binary JPEG frames plus small
JSON `state` messages over a single WebSocket. Any external page can consume it
with `new WebSocket("wss://<host>/ws?t=<token>")`, so the bundled HTML is just
one possible front end and can be replaced later without touching this server.

Protocol (1024 @ ~30Hz, always "latest frame wins"):
  server -> client  <binary JPEG>              one frame per message
  server -> client  {"type":"state", ...}      url/title/tabs/viewport/ai_state
  client -> server  {"cmd":"click","x":0.5,"y":0.5}
                    {"cmd":"scroll","x":0.5,"y":0.5,"dy":-120}
                    {"cmd":"type","text":"hello"}
                    {"cmd":"key","key":"Enter"}
                    {"cmd":"nav","url":"https://example.com"}
                    {"cmd":"back"|"forward"|"reload"}
                    {"cmd":"tab","id":"<target id>"}
                    {"cmd":"viewport","mobile":true}
                    {"cmd":"ai_start"|"ai_resume"|"save_cookies"|"stop"}

Step 2 adds two token-protected HTTP POST routes proxying the loopback control
plane: ``/cp_pause`` (human takeover) and ``/cp_resume`` (safe resume, with an
optional current-domain trust and a non-blocking live profile snapshot).
Step 4 adds a token-protected ``/cp_screenshot`` GET proxy (vision fallback /
diagnostics) and exposes ladder counters in ``/cp_status``.
Step 7 adds token-protected ``/cp_proposal`` (pending proposal metadata),
``/cp_proposal_shot`` (highlighted screenshot PNG) and ``/cp_proposal_decide``
(approve/reject proxy) plus ``session_mode`` / ``proposal_pending`` in
``/cp_status`` for the UI's session-mode badge and co-pilot proposal card.

Auth: shared 16-char token in /tmp/stream.token (0600). `/ws`, `/`, `/cp_status`,
`/cp_pause`, `/cp_resume` and `/cp_screenshot` require `?t=<token>` (or
`x-stream-token`); `/health` and `/stream.js` are public and secret-free. Any
Origin is accepted because the JS UI is expected to live on a different host.

Env: CDP_PORT (9222), LISTEN_HOST (127.0.0.1), LISTEN_PORT (6080),
     STREAM_TOKEN_FILE (/tmp/stream.token), AI_STATE_FILE (/tmp/ai_state.txt),
     CP_SESSION_FILE (/tmp/cp_session.json), BROWSER_AUDIT_BASE (/tmp),
     CP_URL (http://127.0.0.1:6081), CP_TOKEN_FILE (/tmp/cp.token).
"""

import asyncio
import base64
import contextlib
import hmac
import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

try:
    from aiohttp import ClientSession, WSMsgType, web
except ImportError:  # pragma: no cover - the runner installs aiohttp in boot
    print("CHROME_UI_FAIL: aiohttp missing (pip install aiohttp)")
    raise SystemExit(1)

CDP_PORT = int(os.environ.get("CDP_PORT", "9222"))
LISTEN_HOST = os.environ.get("LISTEN_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "6080"))
TOKEN_FILE = os.environ.get("STREAM_TOKEN_FILE", "/tmp/stream.token")
AI_STATE_FILE = os.environ.get("AI_STATE_FILE", "/tmp/ai_state.txt")
AI_GO_FLAG = "/tmp/ai_go.flag"
TAKEOVER_DONE = "/tmp/takeover.done"
STOP_FLAG = "/tmp/artgen_stop_requested"
CP_SESSION_FILE = os.environ.get("CP_SESSION_FILE", "/tmp/cp_session.json")
CP_TOKEN_FILE = os.environ.get("CP_TOKEN_FILE", "/tmp/cp.token")
CP_URL = (os.environ.get("CP_URL") or os.environ.get("CONTROL_PLANE_URL")
          or "http://127.0.0.1:6081").rstrip("/")

HERE = Path(__file__).resolve().parent
WEB_DIR = HERE / "chrome_ui_web"
BROWSER_SAVE_SCRIPT = os.environ.get("BROWSER_SAVE_SCRIPT",
                                     str(HERE / "browser_save.sh"))

MAX_WIDTH = 1024
MAX_HEIGHT = 1024
JPEG_QUALITY = 75
TARGET_REFRESH = 1.5      # seconds between /json/list polls
STATE_INTERVAL = 1.0      # seconds between state broadcasts

VIEWPORTS = {
    "desktop": (1280, 800),
    "mobile": (412, 860),
}

KEYS = {
    "Enter": (13, "\r"),
    "Backspace": (8, ""),
    "Escape": (27, ""),
    "Tab": (9, ""),
}


def log(msg):
    print("CHROME_UI: %s" % msg, flush=True)


def token_from_disk():
    try:
        data = Path(TOKEN_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return data


def ai_state():
    try:
        value = Path(AI_STATE_FILE).read_text(encoding="utf-8").strip().upper()
    except OSError:
        return "IDLE"
    return value or "IDLE"


def touch(path):
    with contextlib.suppress(OSError):
        Path(path).touch()


def cp_token_from_disk():
    try:
        return Path(CP_TOKEN_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def safe_url(raw):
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
        return scheme + ":" if scheme else ""
    host = (parts.hostname or "").lower()
    if not host:
        return scheme + "://"
    return "%s://%s%s" % (scheme, host, parts.path or "")


def read_cp_session():
    try:
        data = json.loads(Path(CP_SESSION_FILE).read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def cp_state_info(session=None):
    session = session if isinstance(session, dict) else read_cp_session()
    paused = bool(session.get("paused", False))
    paused_by = str(session.get("paused_by") or "")
    if not paused:
        state = "RUNNING"
    elif paused_by == "human":
        state = "HUMAN_TAKEOVER"
    else:
        state = "PAUSED_HARD"
    current_url = safe_url(session.get("current_url") or "")
    current_domain = ""
    if current_url and current_url != "about:blank":
        try:
            current_domain = (urlsplit(current_url).hostname or "").lower()
        except ValueError:
            current_domain = ""
    if not current_domain:
        current_domain = str(session.get("current_domain") or "").lower()[:253]
    return {
        "state": state,
        "paused": paused,
        "pause_reason": str(session.get("pause_reason") or "")[:200],
        "paused_by": paused_by,
        "current_url": current_url,
        "current_domain": current_domain,
    }


async def cp_proxy(path, payload):
    token = cp_token_from_disk()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["x-artgen-cp-token"] = token
    try:
        async with ClientSession() as http:
            async with http.post(CP_URL + path, json=payload, headers=headers,
                                 timeout=8) as resp:
                try:
                    body = await resp.json(content_type=None)
                except Exception:
                    body = {"status": "error", "error": "invalid_cp_response"}
                return resp.status, body if isinstance(body, dict) else {
                    "status": "error", "error": "invalid_cp_response"}
    except Exception:
        return 502, {"status": "error", "error": "control_plane_unavailable"}


async def cp_proxy_get(path):
    token = cp_token_from_disk()
    headers = {}
    if token:
        headers["x-artgen-cp-token"] = token
    try:
        async with ClientSession() as http:
            async with http.get(CP_URL + path, headers=headers,
                                timeout=10) as resp:
                try:
                    body = await resp.json(content_type=None)
                except Exception:
                    body = {"status": "error", "error": "invalid_cp_response"}
                return resp.status, body if isinstance(body, dict) else {
                    "status": "error", "error": "invalid_cp_response"}
    except Exception:
        return 502, {"status": "error", "error": "control_plane_unavailable"}


async def cp_proxy_get_raw(path):
    token = cp_token_from_disk()
    headers = {}
    if token:
        headers["x-artgen-cp-token"] = token
    try:
        async with ClientSession() as http:
            async with http.get(CP_URL + path, headers=headers,
                                timeout=10) as resp:
                body = await resp.read()
                ctype = str(resp.headers.get("Content-Type") or "")
                return resp.status, body, ctype
    except Exception:
        return 502, b'{"status":"error","error":"control_plane_unavailable"}', \
            "application/json"


async def run_snapshot():
    try:
        proc = await asyncio.create_subprocess_exec(
            "bash", BROWSER_SAVE_SCRIPT, "--snapshot",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
    except Exception:
        pass


def launch_snapshot():
    try:
        asyncio.ensure_future(run_snapshot())
    except Exception:
        pass


class Streamer:
    """Owns the CDP screencast and the set of connected UI clients."""

    def __init__(self):
        self.clients = set()
        self.ws = None
        self.cdp_id = 0
        self.targets = []
        self.active_id = ""
        self.device = {"width": 1280, "height": 800}
        self.mobile = False
        self.last_frame = 0.0
        self.frames = 0
        self.reconnect = asyncio.Event()
        self._stop = asyncio.Event()

    # -- cdp -------------------------------------------------------------
    async def list_targets(self):
        url = "http://127.0.0.1:%d/json/list" % CDP_PORT
        try:
            async with ClientSession() as http:
                async with http.get(url, timeout=5) as resp:
                    data = await resp.json(content_type=None)
        except Exception:
            return []
        return [t for t in data if isinstance(t, dict)]

    def pick(self, targets):
        pages = [t for t in targets if t.get("type") == "page"]
        if not pages:
            return ""
        if self.active_id:
            for t in pages:
                if t.get("id") == self.active_id:
                    return self.active_id
        # Chrome keeps the most recently active tab near the front of the list.
        return str(pages[0].get("id") or "")

    async def watch_targets(self):
        while not self._stop.is_set():
            targets = await self.list_targets()
            if targets:
                self.targets = targets
                chosen = self.pick(targets)
                if chosen and chosen != self.active_id:
                    self.active_id = chosen
                    if self.ws is not None:
                        log("active tab changed -> reconnect")
                        self.reconnect.set()
            await asyncio.sleep(TARGET_REFRESH)

    async def start_screencast(self):
        await self.send_cdp("Page.enable")
        await self.send_cdp("Page.startScreencast", {
            "format": "jpeg",
            "quality": JPEG_QUALITY,
            "maxWidth": MAX_WIDTH,
            "maxHeight": MAX_HEIGHT,
            "everyNthFrame": 1,
        })

    async def send_cdp(self, method, params=None):
        if self.ws is None or self.ws.closed:
            return None
        self.cdp_id += 1
        payload = {"id": self.cdp_id, "method": method}
        if params:
            payload["params"] = params
        await self.ws.send_json(payload)
        return self.cdp_id

    def target_ws_url(self, targets, target_id):
        for t in targets:
            if t.get("id") == target_id:
                return str(t.get("webSocketDebuggerUrl") or "")
        return ""

    async def pump(self):
        """One attached CDP session: frames in, commands out."""
        targets = self.targets or await self.list_targets()
        if not targets:
            await asyncio.sleep(1.0)
            return
        self.targets = targets
        self.active_id = self.active_id or self.pick(targets)
        ws_url = self.target_ws_url(targets, self.active_id)
        if not ws_url:
            await asyncio.sleep(1.0)
            return

        self.reconnect.clear()
        try:
            async with ClientSession() as http:
                self.ws = await http.ws_connect(ws_url, max_msg_size=16 * 1024 * 1024)
                log("cdp attached target=%s" % self.active_id[:8])
                await self.start_screencast()
                while True:
                    if self.reconnect.is_set() or self.ws.closed:
                        break
                    try:
                        msg = await self.ws.receive(timeout=TARGET_REFRESH)
                    except asyncio.TimeoutError:
                        continue
                    if msg.type == WSMsgType.BINARY:
                        continue
                    if msg.type == WSMsgType.ERROR:
                        break
                    if msg.type != WSMsgType.TEXT:
                        if msg.type in (WSMsgType.CLOSED, WSMsgType.CLOSING):
                            break
                        continue
                    await self.handle_cdp(msg.data)
        except Exception as exc:
            log("cdp session ended: %s" % str(exc)[:120])
        finally:
            if self.ws is not None:
                with contextlib.suppress(Exception):
                    await self.ws.close()
            self.ws = None
        await asyncio.sleep(0.4)

    async def handle_cdp(self, raw):
        try:
            event = json.loads(raw)
        except ValueError:
            return
        if event.get("method") != "Page.screencastFrame":
            return
        params = event.get("params") or {}
        metadata = params.get("metadata") or {}
        width = int(metadata.get("deviceWidth") or self.device["width"])
        height = int(metadata.get("deviceHeight") or self.device["height"])
        self.device = {"width": width, "height": height}
        # Ack before anything else: Chrome paces the next frame on this.
        await self.send_cdp("Page.screencastFrameAck",
                            {"sessionId": params.get("sessionId")})
        try:
            frame = base64.b64decode(params.get("data") or "")
        except Exception:
            return
        if len(frame) < 1000:
            return
        self.frames += 1
        self.last_frame = time.time()
        self.publish(frame)

    # -- clients ---------------------------------------------------------
    def publish(self, frame):
        for client in list(self.clients):
            client.pending = frame          # latest frame wins, older is dropped
            client.wake.set()

    def state_payload(self):
        pages = [t for t in self.targets if t.get("type") == "page"]
        active = {}
        for t in pages:
            if t.get("id") == self.active_id:
                active = t
                break
        tabs = [{
            "id": str(t.get("id") or ""),
            "url": str(t.get("url") or ""),
            "title": str(t.get("title") or ""),
        } for t in pages[:12]]
        payload = {
            "type": "state",
            "url": str(active.get("url") or ""),
            "title": str(active.get("title") or ""),
            "tabs": tabs,
            "viewport": {
                "width": self.device["width"],
                "height": self.device["height"],
                "mobile": self.mobile,
                "target": "mobile" if self.mobile else "desktop",
            },
            "ai_state": ai_state(),
            "countdown_sec": 0,
            "clients": len(self.clients),
            "frames": self.frames,
        }
        return payload

    def state_json(self):
        return json.dumps(self.state_payload(), separators=(",", ":"))
    # -- commands --------------------------------------------------------
    async def command(self, data):
        cmd = str(data.get("cmd") or "").lower()
        if cmd in ("ai_start", "ai_resume", "save_cookies", "stop"):
            await self.control(cmd)
            return
        if cmd == "click":
            await self.click(data)
        elif cmd == "scroll":
            await self.scroll(data)
        elif cmd == "type":
            await self.send_cdp("Input.insertText", {"text": str(data.get("text") or "")[:400]})
        elif cmd == "key":
            await self.key(str(data.get("key") or "Enter"))
        elif cmd == "nav":
            url = str(data.get("url") or "").strip()
            if url:
                if not url.startswith(("http://", "https://", "about:")):
                    url = "https://" + url
                await self.send_cdp("Page.navigate", {"url": url})
        elif cmd == "back":
            await self.eval_js("history.back()")
        elif cmd == "forward":
            await self.eval_js("history.forward()")
        elif cmd == "reload":
            await self.send_cdp("Page.reload", {"ignoreCache": False})
        elif cmd == "tab":
            target = str(data.get("id") or "")
            if target and target != self.active_id:
                self.active_id = target
                self.reconnect.set()
        elif cmd == "viewport":
            await self.set_viewport(bool(data.get("mobile")))
        else:
            log("unknown cmd=%s" % cmd[:20])

    async def eval_js(self, expression):
        await self.send_cdp("Runtime.evaluate", {"expression": expression})

    def _px(self, data):
        try:
            x = min(1.0, max(0.0, float(data.get("x", 0.5))))
            y = min(1.0, max(0.0, float(data.get("y", 0.5))))
        except (TypeError, ValueError):
            x, y = 0.5, 0.5
        return int(round(x * self.device["width"])), int(round(y * self.device["height"]))

    async def click(self, data):
        px, py = self._px(data)
        base = {"x": px, "y": py, "button": "left", "clickCount": 1}
        await self.send_cdp("Input.dispatchMouseEvent", dict(base, type="mouseMoved",
                                                             button="none", clickCount=0))
        await self.send_cdp("Input.dispatchMouseEvent", dict(base, type="mousePressed"))
        await self.send_cdp("Input.dispatchMouseEvent", dict(base, type="mouseReleased"))

    async def scroll(self, data):
        px, py = self._px(data)
        try:
            dy = float(data.get("dy", 0))
        except (TypeError, ValueError):
            dy = 0.0
        await self.send_cdp("Input.dispatchMouseEvent", {
            "type": "mouseWheel", "x": px, "y": py,
            "deltaX": 0, "deltaY": dy, "button": "none",
        })

    async def key(self, name):
        virtual, text = KEYS.get(name, KEYS["Enter"])
        common = {"key": name, "code": name, "windowsVirtualKeyCode": virtual,
                  "nativeVirtualKeyCode": virtual}
        await self.send_cdp("Input.dispatchKeyEvent", dict(common, type="keyDown", text=text))
        await self.send_cdp("Input.dispatchKeyEvent", dict(common, type="keyUp"))

    async def set_viewport(self, mobile):
        width, height = VIEWPORTS["mobile" if mobile else "desktop"]
        self.mobile = mobile
        await self.send_cdp("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": height, "deviceScaleFactor": 1,
            "mobile": mobile,
        })
        # Restart the screencast so the new geometry is what we stream.
        with contextlib.suppress(Exception):
            await self.send_cdp("Page.stopScreencast")
        await self.start_screencast()

    async def control(self, cmd):
        if cmd == "ai_start":
            touch(AI_GO_FLAG)
            log("control ai_start")
        elif cmd == "ai_resume":
            touch(TAKEOVER_DONE)
            log("control ai_resume")
        elif cmd == "stop":
            touch(STOP_FLAG)
            log("control stop")
        elif cmd == "save_cookies":
            log("control save_cookies")
            script = HERE / "browser_save.sh"
            with contextlib.suppress(Exception):
                await asyncio.create_subprocess_exec(
                    "bash", str(script),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )


class Client:
    def __init__(self, ws):
        self.ws = ws
        self.pending = None
        self.wake = asyncio.Event()


def make_app(streamer):
    async def health(_request):
        return web.json_response({
            "ok": True,
            "mode": "cdp_stream",
            "clients": len(streamer.clients),
            "cdp": streamer.ws is not None,
            "frames": streamer.frames,
        })

    def authorized(request):
        expected = token_from_disk()
        given = request.query.get("t") or request.headers.get("x-stream-token") or ""
        if not expected or not given:
            return False
        return hmac.compare_digest(expected, given)

    async def cp_status(request):
        if not authorized(request):
            return web.Response(status=403, text="forbidden\n")
        session = read_cp_session()
        info = cp_state_info(session)
        # Fall back to the live CDP target URL so the banner can show the domain
        # even when the session file predates a human navigation.
        if not info["current_domain"]:
            for target in streamer.targets:
                if not isinstance(target, dict) or target.get("type") != "page":
                    continue
                url = safe_url(target.get("url") or "")
                host = ""
                try:
                    host = (urlsplit(url).hostname or "").lower() if url else ""
                except ValueError:
                    host = ""
                if host:
                    info["current_url"] = url
                    info["current_domain"] = host
                    break
        task = "".join(
            ch for ch in str(session.get("task_id") or "manual")
            if ch.isalnum() or ch in "_-"
        )[:60] or "manual"
        audit_dir = Path(os.environ.get("BROWSER_AUDIT_BASE", "/tmp")) / (
            "browser_audit_" + task)
        entries = 0
        blocked = 0
        tier1 = tier2 = tier3 = failures = 0
        guidance_updates = []
        proposal_created = set()
        proposal_approved = set()
        proposal_rejected = set()
        try:
            for line in (audit_dir / "audit.jsonl").read_text(
                    encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                entries += 1
                try:
                    item = json.loads(line)
                except Exception:
                    continue
                if not isinstance(item, dict):
                    continue
                if str(item.get("decision") or "").upper() in ("BLOCK", "HARD_PAUSE"):
                    blocked += 1
                evt = str(item.get("event") or "").upper()
                if evt in ("PROPOSAL_CREATED", "PROPOSAL_APPROVED",
                           "PROPOSAL_REJECTED"):
                    pid = str(item.get("proposal_id") or "").strip()
                    if pid:
                        if evt == "PROPOSAL_CREATED":
                            proposal_created.add(pid)
                        elif evt == "PROPOSAL_APPROVED":
                            proposal_approved.add(pid)
                        else:
                            proposal_rejected.add(pid)
                if item.get("event") == "LADDER_TIER":
                    if item.get("ok") is True:
                        try:
                            tier = int(item.get("tier") or 0)
                        except (TypeError, ValueError):
                            tier = 0
                        if tier == 1:
                            tier1 += 1
                        elif tier == 2:
                            tier2 += 1
                        elif tier == 3:
                            tier3 += 1
                    else:
                        failures += 1
                    if item.get("guidance_updated"):
                        label = str(item.get("guidance_label") or "").strip()[:120]
                        if not label:
                            label = "%s/%s" % (
                                str(item.get("site_name") or "unknown"),
                                str(item.get("action") or "action"))
                        if label and label not in guidance_updates and len(guidance_updates) < 20:
                            guidance_updates.append(label)
        except OSError:
            pass
        ladder = {
            "tier1_hits": tier1,
            "tier2_hits": tier2,
            "tier3_hits": tier3,
            "ladder_failures": failures,
            "guidance_updates": guidance_updates,
        }
        allowed = session.get("allowed_domains") or []
        if not isinstance(allowed, list):
            allowed = []
        mode_raw = str(session.get("session_mode") or "autonomous").strip().lower()
        if mode_raw == "copilot":
            mode_raw = "co-pilot"
        if mode_raw not in ("autonomous", "co-pilot", "manual"):
            mode_raw = "autonomous"
        proposal_pending = bool(proposal_created - proposal_approved - proposal_rejected)
        proposal_total = len(proposal_created)
        proposal_ok = len(proposal_approved)
        proposal_bad = len(proposal_rejected)
        proposal = None
        p_status, p_body = await cp_proxy_get("/cp/proposal")
        if p_status == 200 and isinstance(p_body, dict):
            proposal_pending = bool(p_body.get("proposal_pending"))
            raw_prop = p_body.get("proposal")
            proposal = raw_prop if isinstance(raw_prop, dict) else None
            try:
                proposal_total = int(p_body.get("proposals_total") or 0)
                proposal_ok = int(p_body.get("proposals_approved") or 0)
                proposal_bad = int(p_body.get("proposals_rejected") or 0)
            except (TypeError, ValueError):
                pass
        return web.json_response({
            "status": "ok",
            "state": info["state"],
            "cp_state": info["state"],
            "paused": info["paused"],
            "pause_reason": info["pause_reason"],
            "paused_by": info["paused_by"],
            "current_domain": info["current_domain"],
            "current_url": info["current_url"],
            "session_mode": mode_raw,
            "proposal_pending": proposal_pending,
            "proposal": proposal,
            "proposals_total": proposal_total,
            "proposals_approved": proposal_ok,
            "proposals_rejected": proposal_bad,
            "session": {
                "task_id": task,
                "profile_name": str(session.get("profile_name") or "default")[:40],
                "session_mode": mode_raw,
                "paused": info["paused"],
                "state": info["state"],
                "pause_reason": info["pause_reason"],
                "paused_by": info["paused_by"],
                "current_domain": info["current_domain"],
            },
            "allowed_domains": [str(d)[:253] for d in allowed],
            "audit": {
                "entries": entries, "blocked": blocked,
                "tier1_hits": tier1, "tier2_hits": tier2,
                "tier3_hits": tier3, "ladder_failures": failures,
                "guidance_updates": guidance_updates,
                "proposals_total": proposal_total,
                "proposals_approved": proposal_ok,
                "proposals_rejected": proposal_bad,
                "proposal_pending": proposal_pending,
            },
            "ladder": ladder,
        })

    async def cp_pause(request):
        if not authorized(request):
            return web.Response(status=403, text="forbidden\n")
        try:
            data = await request.json()
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        payload = {
            "reason": str(data.get("reason") or "human takeover")[:200],
            "paused_by": "human",
        }
        for key in ("domain", "current_url"):
            if data.get(key):
                payload[key] = str(data.get(key))[:500]
        if data.get("screenshot") is False:
            payload["screenshot"] = False
        status, body = await cp_proxy("/cp/pause", payload)
        return web.json_response(body, status=status,
                                 headers={"Cache-Control": "no-store"})

    async def cp_resume(request):
        if not authorized(request):
            return web.Response(status=403, text="forbidden\n")
        try:
            data = await request.json()
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        allow = data.get("allow_current_domain") is True or str(
            data.get("allow_current_domain") or "").strip().lower() in ("1", "true", "yes")
        payload = {"allow_current_domain": allow}
        for key in ("note", "current_url", "stage"):
            if data.get(key):
                payload[key] = str(data.get(key))[:500]
        status, body = await cp_proxy("/cp/resume", payload)
        if status == 200:
            launch_snapshot()
        return web.json_response(body, status=status,
                                 headers={"Cache-Control": "no-store"})

    async def cp_screenshot(request):
        if not authorized(request):
            return web.Response(status=403, text="forbidden\n")
        status, body = await cp_proxy_get("/cp/screenshot")
        return web.json_response(body, status=status,
                                 headers={"Cache-Control": "no-store"})

    async def cp_proposal(request):
        if not authorized(request):
            return web.Response(status=403, text="forbidden\n")
        status, body = await cp_proxy_get("/cp/proposal")
        return web.json_response(body, status=status,
                                 headers={"Cache-Control": "no-store"})

    async def cp_proposal_shot(request):
        if not authorized(request):
            return web.Response(status=403, text="forbidden\n")
        status, body, ctype = await cp_proxy_get_raw("/cp/proposal/screenshot")
        if status == 200 and ctype.lower().startswith("image/"):
            return web.Response(body=body, status=200, content_type=ctype.split(";")[0],
                                headers={"Cache-Control": "no-store"})
        try:
            parsed = json.loads(body.decode("utf-8", errors="replace"))
        except Exception:
            parsed = {"status": "error", "error": "proposal_screenshot_missing",
                      "code": "PROPOSAL_SCREENSHOT_MISSING"}
        if not isinstance(parsed, dict):
            parsed = {"status": "error", "error": "proposal_screenshot_missing",
                      "code": "PROPOSAL_SCREENSHOT_MISSING"}
        return web.json_response(parsed, status=status,
                                 headers={"Cache-Control": "no-store"})

    async def cp_proposal_decide(request):
        if not authorized(request):
            return web.Response(status=403, text="forbidden\n")
        try:
            data = await request.json()
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        payload = {}
        for key in ("proposal_id", "decision", "note"):
            if data.get(key) is not None:
                payload[key] = str(data.get(key))[:200]
        status, body = await cp_proxy("/cp/proposal/decide", payload)
        return web.json_response(body, status=status,
                                 headers={"Cache-Control": "no-store"})

    async def index(request):
        if not authorized(request):
            return web.Response(status=403, text="token required: add ?t=<token>\n")
        page = WEB_DIR / "index.html"
        if not page.is_file():
            return web.Response(status=500, text="ui missing\n")
        return web.FileResponse(page, headers={"Content-Type": "text/html; charset=utf-8",
                                               "Cache-Control": "no-store"})

    async def stream_js(_request):
        js = WEB_DIR / "stream.js"
        if not js.is_file():
            return web.Response(status=404, text="missing\n")
        return web.FileResponse(js, headers={"Content-Type": "application/javascript",
                                             "Cache-Control": "no-store"})

    async def ws_handler(request):
        if not authorized(request):
            return web.Response(status=403, text="forbidden\n")
        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=2 * 1024 * 1024)
        await ws.prepare(request)
        client = Client(ws)
        streamer.clients.add(client)
        log("client connected total=%d" % len(streamer.clients))

        async def sender():
            last_state = 0.0
            while not ws.closed:
                now = time.time()
                if now - last_state >= STATE_INTERVAL:
                    last_state = now
                    try:
                        await ws.send_str(streamer.state_json())
                    except Exception:
                        break
                try:
                    await asyncio.wait_for(client.wake.wait(), timeout=0.25)
                except asyncio.TimeoutError:
                    continue
                client.wake.clear()
                frame = client.pending
                client.pending = None
                if not frame:
                    continue
                try:
                    await ws.send_bytes(frame)
                except Exception:
                    break

        task = asyncio.ensure_future(sender())
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                    except ValueError:
                        continue
                    if isinstance(data, dict):
                        try:
                            await streamer.command(data)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            log("command failed: %s" % str(exc)[:120])
                elif msg.type in (WSMsgType.CLOSED, WSMsgType.ERROR):
                    break
        finally:
            task.cancel()
            # asyncio.CancelledError inherits BaseException (not Exception) on
            # Python 3.8+, so suppress it explicitly or cleanup is skipped and
            # every disconnected browser leaks in streamer.clients forever.
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await task
            streamer.clients.discard(client)
            client.pending = None
            log("client gone total=%d" % len(streamer.clients))
        return ws

    app = web.Application()
    app.router.add_get("/health", health)
    app.router.add_get("/cp_status", cp_status)
    app.router.add_post("/cp_pause", cp_pause)
    app.router.add_post("/cp_resume", cp_resume)
    app.router.add_get("/cp_screenshot", cp_screenshot)
    app.router.add_get("/cp_proposal", cp_proposal)
    app.router.add_get("/cp_proposal_shot", cp_proposal_shot)
    app.router.add_post("/cp_proposal_decide", cp_proposal_decide)
    app.router.add_get("/", index)
    app.router.add_get("/stream.js", stream_js)
    app.router.add_get("/ws", ws_handler)

    async def on_startup(_app):
        streamer._stop.clear()

    app.on_startup.append(on_startup)
    return app


async def keep_attached(streamer):
    """Re-attach to CDP forever; pump() returns on every disconnect."""
    while True:
        try:
            await streamer.pump()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log("pump crashed: %s" % str(exc)[:120])
        await asyncio.sleep(1.0)


async def main():
    streamer = Streamer()
    if not token_from_disk():
        log("warn: no token at %s - /ws will reject until boot writes one" % TOKEN_FILE)
    tasks = [
        asyncio.ensure_future(streamer.watch_targets()),
        asyncio.ensure_future(keep_attached(streamer)),
    ]

    runner = web.AppRunner(make_app(streamer), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, LISTEN_HOST, LISTEN_PORT)
    await site.start()
    log("listening http://%s:%d (web=%s)" % (LISTEN_HOST, LISTEN_PORT, WEB_DIR))
    try:
        await asyncio.Event().wait()
    finally:
        for task in tasks:
            task.cancel()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
