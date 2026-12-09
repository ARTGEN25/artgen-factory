#!/usr/bin/env python3
"""apps/stream-ui/server.py - standalone Chrome CDP screencast stream server.

This is the packaged, self-contained copy of `_shared/chrome_ui.py`. It serves
the UI sitting next to it (`index.html` + `stream.js`) and runs on its own:

    Chrome (CDP :9222) --screencast--> server.py (:6080) --WS/JPEG--> any UI

API in one line: a WebSocket at `/ws?t=<token>` sends binary JPEG frames plus
small JSON `state` messages, and accepts JSON commands for input/navigation.

    server -> client  <binary JPEG>              one frame per message (max 1024px)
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

Auth: shared token file (default /tmp/stream.token, 0600). `/ws` and `/` need
`?t=<token>`; `/health` and `/stream.js` are public and secret-free. Any Origin
is accepted, so the UI may live on a completely different host.

Local run (see README.md):
    python3 server.py                 # needs aiohttp + a Chrome on :9222

Env: CDP_PORT (9222), LISTEN_HOST (127.0.0.1), LISTEN_PORT (6080),
     STREAM_TOKEN_FILE (/tmp/stream.token), AI_STATE_FILE (/tmp/ai_state.txt).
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

try:
    from aiohttp import ClientSession, WSMsgType, web
except ImportError:  # pragma: no cover - install aiohttp to run this server
    print("STREAM_UI_FAIL: aiohttp missing (pip install aiohttp)")
    raise SystemExit(1)

CDP_PORT = int(os.environ.get("CDP_PORT", "9222"))
LISTEN_HOST = os.environ.get("LISTEN_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "6080"))
TOKEN_FILE = os.environ.get("STREAM_TOKEN_FILE", "/tmp/stream.token")
AI_STATE_FILE = os.environ.get("AI_STATE_FILE", "/tmp/ai_state.txt")
AI_GO_FLAG = "/tmp/ai_go.flag"
TAKEOVER_DONE = "/tmp/takeover.done"
STOP_FLAG = "/tmp/artgen_stop_requested"

HERE = Path(__file__).resolve().parent
# Standalone bundle: serve the UI from this folder. If someone drops this file
# into the factory tree instead, fall back to the shared web directory.
WEB_DIR = HERE if (HERE / "index.html").is_file() else HERE / "chrome_ui_web"
# `save_cookies` shells out to the factory's profile saver when it is reachable.
SAVE_SCRIPT = HERE / "browser_save.sh"
if not SAVE_SCRIPT.is_file():
    SAVE_SCRIPT = HERE.parent.parent / "_shared" / "browser_save.sh"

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
    print("STREAM_UI: %s" % msg, flush=True)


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
        return {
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
        await self.send_cdp("Input.dispatchMouseEvent",
                            dict(base, type="mouseMoved", button="none", clickCount=0))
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
            with contextlib.suppress(Exception):
                await asyncio.create_subprocess_exec(
                    "bash", str(SAVE_SCRIPT),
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
                        await streamer.command(data)
                elif msg.type in (WSMsgType.CLOSED, WSMsgType.ERROR):
                    break
        finally:
            task.cancel()
            with contextlib.suppress(Exception):
                await task
            streamer.clients.discard(client)
            log("client gone total=%d" % len(streamer.clients))
        return ws

    app = web.Application()
    app.router.add_get("/health", health)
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
        log("warn: no token at %s - /ws will reject until one is written" % TOKEN_FILE)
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
