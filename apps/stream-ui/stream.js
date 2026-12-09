/* stream.js — minimal vanilla client for server.py (Chrome CDP stream).
 *
 * ============================================================================
 *  PLUG-IN POINT — this is the only line you normally need to change.
 *
 *  STREAM_URL: full WebSocket URL of the stream server, token included:
 *      const STREAM_URL = "wss://your-host.example/ws?t=YOUR_TOKEN";
 *
 *  Leave it as "" to auto-derive from the page URL, which is what the bundled
 *  server does:  ws(s)://<current host>/ws?t=<token from ?t=...>
 *  (the one-tap URL is https://<host>/?t=<token>).
 *
 *  Any UI on any host can consume the stream with only this value set; no
 *  other code here is server-specific.
 * ============================================================================
 */
const STREAM_URL = "";

(function () {
  "use strict";

  const params = new URLSearchParams(location.search);
  const token = params.get("t") || "";

  const el = {
    dot: document.getElementById("dot"),
    title: document.getElementById("title"),
    url: document.getElementById("url"),
    badge: document.getElementById("badge"),
    screen: document.getElementById("screen"),
    hint: document.getElementById("hint"),
    nav: document.getElementById("nav"),
    back: document.getElementById("back"),
    fwd: document.getElementById("fwd"),
    reload: document.getElementById("reload"),
    go: document.getElementById("go"),
    kb: document.getElementById("kb"),
    mobile: document.getElementById("mobile"),
    ai: document.getElementById("ai"),
    resume: document.getElementById("resume"),
    save: document.getElementById("save"),
    stop: document.getElementById("stop"),
  };

  function wsURL() {
    if (STREAM_URL) {
      return STREAM_URL.includes("?")
        ? STREAM_URL + "&t=" + encodeURIComponent(token)
        : STREAM_URL + "?t=" + encodeURIComponent(token);
    }
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    return proto + "//" + location.host + "/ws?t=" + encodeURIComponent(token);
  }

  let ws = null;
  let retry = 0;
  let firstFrame = false;
  let objectURL = null;
  let mobileOn = false;
  let kbOn = false;
  let lastPointer = null;

  /* ---------------- connection ---------------- */

  function setOnline(on) {
    el.dot.classList.toggle("on", on);
  }

  function connect() {
    setOnline(false);
    try {
      ws = new WebSocket(wsURL());
    } catch (err) {
      scheduleRetry();
      return;
    }
    ws.binaryType = "blob";

    ws.onopen = () => {
      retry = 0;
      setOnline(true);
      el.url.textContent = "stream connected";
    };

    ws.onmessage = (ev) => {
      if (typeof ev.data === "string") {
        handleState(ev.data);
      } else {
        drawFrame(ev.data);
      }
    };

    ws.onclose = () => {
      setOnline(false);
      scheduleRetry();
    };
    ws.onerror = () => {
      try { ws.close(); } catch (_) {}
    };
  }

  function scheduleRetry() {
    retry = Math.min(retry + 1, 6);
    setTimeout(connect, 400 * retry);
  }

  function send(obj) {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    ws.send(JSON.stringify(obj));
  }

  /* ---------------- frames ---------------- */

  function drawFrame(blob) {
    const next = URL.createObjectURL(blob);
    const img = new Image();
    img.onload = () => {
      el.screen.src = next;
      if (objectURL) URL.revokeObjectURL(objectURL);
      objectURL = next;
      if (!firstFrame) {
        firstFrame = true;
        el.hint.classList.add("gone");
      }
    };
    img.onerror = () => URL.revokeObjectURL(next);
    img.src = next;
  }

  /* ---------------- state ---------------- */

  function handleState(raw) {
    let st;
    try { st = JSON.parse(raw); } catch (_) { return; }
    if (st.type !== "state") return;

    if (st.title) el.title.textContent = st.title;
    if (st.url) el.url.textContent = st.url;

    const mode = (st.ai_state || "IDLE").toUpperCase();
    el.badge.textContent = mode;
    el.badge.className = "";
    if (mode !== "IDLE") el.badge.classList.add(mode);

    mobileOn = !!(st.viewport && st.viewport.mobile);
    el.mobile.classList.toggle("primary", mobileOn);
    el.ai.classList.toggle("primary", mode === "IDLE" || mode === "DONE");
  }

  /* ---------------- input: pointer ---------------- */

  function norm(ev) {
    const r = el.screen.getBoundingClientRect();
    if (!r.width || !r.height) return { x: 0.5, y: 0.5 };
    return {
      x: Math.min(1, Math.max(0, (ev.clientX - r.left) / r.width)),
      y: Math.min(1, Math.max(0, (ev.clientY - r.top) / r.height)),
    };
  }

  el.screen.addEventListener("pointerdown", (ev) => {
    lastPointer = { x: ev.clientX, y: ev.clientY, at: Date.now() };
    el.screen.focus();
  });

  el.screen.addEventListener("pointerup", (ev) => {
    if (!lastPointer) return;
    const moved = Math.hypot(ev.clientX - lastPointer.x, ev.clientY - lastPointer.y);
    const quick = Date.now() - lastPointer.at < 700;
    lastPointer = null;
    if (moved > 12 || !quick) return;
    const p = norm(ev);
    send({ cmd: "click", x: p.x, y: p.y });
  });

  el.screen.addEventListener("wheel", (ev) => {
    ev.preventDefault();
    const p = norm(ev);
    send({ cmd: "scroll", x: p.x, y: p.y, dy: Math.round(ev.deltaY) });
  }, { passive: false });

  /* ---------------- input: keyboard ---------------- */

  const SPECIAL = new Set(["Enter", "Backspace", "Escape", "Tab"]);

  window.addEventListener("keydown", (ev) => {
    if (!kbOn) return;
    const tag = (ev.target && ev.target.tagName) || "";
    if (tag === "INPUT" || tag === "TEXTAREA") return;

    if (SPECIAL.has(ev.key)) {
      ev.preventDefault();
      send({ cmd: "key", key: ev.key });
      return;
    }
    if (ev.key.length === 1 && !ev.ctrlKey && !ev.metaKey) {
      ev.preventDefault();
      send({ cmd: "type", text: ev.key });
    }
  });

  /* ---------------- toolbar ---------------- */

  el.back.addEventListener("click", () => send({ cmd: "back" }));
  el.fwd.addEventListener("click", () => send({ cmd: "forward" }));
  el.reload.addEventListener("click", () => send({ cmd: "reload" }));

  function go() {
    const value = el.nav.value.trim();
    if (!value) return;
    send({ cmd: "nav", url: value });
    el.nav.value = "";
  }
  el.go.addEventListener("click", go);
  el.nav.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") { ev.preventDefault(); go(); }
  });

  el.kb.addEventListener("click", () => {
    kbOn = !kbOn;
    el.kb.classList.toggle("primary", kbOn);
    if (kbOn) el.screen.focus();
  });

  el.mobile.addEventListener("click", () => {
    mobileOn = !mobileOn;
    send({ cmd: "viewport", mobile: mobileOn });
  });

  el.ai.addEventListener("click", () => send({ cmd: "ai_start" }));
  el.resume.addEventListener("click", () => send({ cmd: "ai_resume" }));
  el.save.addEventListener("click", () => send({ cmd: "save_cookies" }));
  el.stop.addEventListener("click", () => {
    if (confirm("End the live browser session?")) send({ cmd: "stop" });
  });

  connect();
})();
