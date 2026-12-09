# Stream UI — Chrome CDP screencast + browser remote control

A tiny, framework-free live view of a real Chrome window. One WebSocket carries
binary JPEG frames one way and small JSON commands the other way. There is no
build step, no npm, no bundler: `index.html` + `stream.js` + `server.py`.

```
Chrome (CDP :9222) --screencast--> server.py (:6080) --WS/JPEG--> any UI
```

Files:

| File | Purpose |
| --- | --- |
| `index.html` | the bundled UI (toolbar, live screen, AI badge) |
| `stream.js` | the bundled client; `STREAM_URL` at the top is the plug-in point |
| `server.py` | standalone stream server (aiohttp); serves this folder |

---

## Plug in your own UI (one line)

Any page, on any host, can consume the stream. Set exactly one value at the top
of `stream.js`:

```js
// full WebSocket URL of the stream server, token included
const STREAM_URL = "wss://your-host.example/ws?t=YOUR_TOKEN";
```

Leave it as `""` to auto-derive from the page URL instead — this is what the
bundled server expects:

```
ws(s)://<current host>/ws?t=<token from ?t=...>
```

The one-tap URL has the shape `https://<host>/?t=<token>`. `/` and `/ws` require
the token; `/health` and `/stream.js` are public and carry no secrets. Any
`Origin` is accepted, so hosting the UI on Vercel/Cloudflare/somewhere else is
fine — CORS does not apply to WebSockets.

Consumer skeleton:

```html
<script>
const ws = new WebSocket(STREAM_URL);
ws.binaryType = "arraybuffer";
ws.onmessage = (ev) => {
  if (typeof ev.data === "string") {
    const state = JSON.parse(ev.data);   // {"type":"state", ...}
  } else {
    const blob = new Blob([ev.data], { type: "image/jpeg" });
    document.querySelector("img").src = URL.createObjectURL(blob);
  }
};
</script>
```

---

## Incoming messages (server → client)

**Binary: one JPEG per message.** Frames are at most **1024 px** on the long
side (`quality 75`). Encoding starts with `FF D8`; sizes are typically tens of
KB. Delivery is "latest frame wins" — slow clients drop old frames instead of
queueing, so the view stays live.

**Text: JSON `state`, about once per second:**

```json
{
  "type": "state",
  "url": "https://www.google.com/",
  "title": "Google",
  "tabs": [{ "id": "ABC123", "url": "…", "title": "…" }],
  "viewport": { "width": 1280, "height": 800, "mobile": false, "target": "desktop" },
  "ai_state": "IDLE",
  "countdown_sec": 0,
  "clients": 1,
  "frames": 394
}
```

`ai_state` mirrors `/tmp/ai_state.txt` and is one of `IDLE`, `COUNTDOWN`,
`AI_RUNNING`, `DONE` (the worker writes it; the UI only displays it).

**Note on frame rate:** CDP screencast is *change-driven*, capped at ~30 Hz
(`everyNthFrame: 1`). A moving page streams continuously; a static page sends
almost nothing. That is intentional — it keeps bandwidth near zero when nothing
happens.

---

## Outgoing commands (client → server)

All messages are JSON text. Coordinates are **normalized** `0.0 … 1.0` relative
to the captured frame, so they are resolution-independent.

| Command | JSON | Effect |
| --- | --- | --- |
| `click` | `{"cmd":"click","x":0.5,"y":0.42}` | left click at that point |
| `scroll` | `{"cmd":"scroll","x":0.5,"y":0.5,"dy":-600}` | mouse wheel; negative = up |
| `type` | `{"cmd":"type","text":"hello"}` | insert text (max 400 chars) |
| `key` | `{"cmd":"key","key":"Enter"}` | `Enter`, `Backspace`, `Escape`, `Tab` |
| `nav` | `{"cmd":"nav","url":"https://example.com"}` | navigate (adds `https://` if missing) |
| `back` | `{"cmd":"back"}` | history back |
| `forward` | `{"cmd":"forward"}` | history forward |
| `reload` | `{"cmd":"reload"}` | reload current page |
| `tab` | `{"cmd":"tab","id":"ABC123"}` | switch the streamed tab (ids from `state.tabs`) |
| `viewport` | `{"cmd":"viewport","mobile":true}` | emulate a phone viewport (412×860) or desktop (1280×800) |
| `ai_start` | `{"cmd":"ai_start"}` | hand control to the agent now (`/tmp/ai_go.flag`) |
| `ai_resume` | `{"cmd":"ai_resume"}` | take control back / release a takeover (`/tmp/takeover.done`) |
| `save_cookies` | `{"cmd":"save_cookies"}` | run the profile saver in the background |
| `stop` | `{"cmd":"stop"}` | end the live session (`/tmp/artgen_stop_requested`) |

`ai_start`, `ai_resume`, `save_cookies`, and `stop` are file-signal controls used
by the ARTGEN worker; they are harmless no-ops when no worker is listening.

---

## Run locally (UI testing)

1. **Chrome with CDP** (any Chrome/Chromium):

   ```sh
   google-chrome \
     --user-data-dir=/tmp/chrome-ui-dev \
     --remote-debugging-port=9222 \
     --no-first-run --no-default-browser-check \
     --window-size=1280,800 \
     https://www.google.com/ &
   ```

2. **Token** (the server reads it from disk, never from argv):

   ```sh
   umask 077 && openssl rand -hex 8 > /tmp/stream.token
   chmod 600 /tmp/stream.token
   ```

3. **Run the server** (Python 3.10+, `pip install aiohttp`):

   ```sh
   python3 server.py
   # STREAM_UI: listening http://127.0.0.1:6080 (web=…/apps/stream-ui)
   ```

4. **Open the UI** with the token in the query string:

   ```
   http://127.0.0.1:6080/?t=$(cat /tmp/stream.token)
   ```

   Health check (public, no token needed):

   ```sh
   curl -s http://127.0.0.1:6080/health
   # {"ok": true, "mode": "cdp_stream", "cdp": true, "frames": 12, ...}
   ```

Useful env vars: `CDP_PORT` (default `9222`), `LISTEN_HOST` (`127.0.0.1`),
`LISTEN_PORT` (`6080`), `STREAM_TOKEN_FILE` (`/tmp/stream.token`),
`AI_STATE_FILE` (`/tmp/ai_state.txt`).

Binding to `LISTEN_HOST=0.0.0.0` exposes the UI on your LAN; keep the token
secret, anyone holding it can drive the browser.
