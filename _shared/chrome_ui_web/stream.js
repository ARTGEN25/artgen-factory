/* stream.js — minimal vanilla client for chrome_ui.py
 *
 * The only thing worth editing to point this UI at another server is STREAM_URL.
 * Leave it empty to auto-derive from the page URL: ws(s)://<host>/ws?t=<token>.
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
    cpState: document.getElementById("cp_state"),
    cpReason: document.getElementById("cp_reason"),
    cpDomain: document.getElementById("cp_domain"),
    cpMsg: document.getElementById("cp_msg"),
    cpPause: document.getElementById("cp_pause"),
    cpResumeTrust: document.getElementById("cp_resume_trust"),
    cpResumeOnly: document.getElementById("cp_resume_only"),
    cpMode: document.getElementById("cp_mode"),
    cpCard: document.getElementById("cp_card"),
    cpCardAction: document.getElementById("cp_card_action"),
    cpCardTarget: document.getElementById("cp_card_target"),
    cpCardDomain: document.getElementById("cp_card_domain"),
    cpCardReason: document.getElementById("cp_card_reason"),
    cpCardShot: document.getElementById("cp_card_shot"),
    cpCardApprove: document.getElementById("cp_card_approve"),
    cpCardReject: document.getElementById("cp_card_reject"),
    cpCardMsg: document.getElementById("cp_card_msg"),
  };
  let currentProposalId = "";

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
  let retryTimer = null;
  let connectGen = 0;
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
    if (retryTimer !== null) {
      clearTimeout(retryTimer);
      retryTimer = null;
    }
    const gen = ++connectGen;
    setOnline(false);
    let sock;
    try {
      sock = new WebSocket(wsURL());
    } catch (err) {
      scheduleRetry();
      return;
    }
    ws = sock;
    sock.binaryType = "blob";

    const current = () => gen === connectGen && ws === sock;

    sock.onopen = () => {
      if (!current()) return;
      retry = 0;
      setOnline(true);
      el.url.textContent = "stream connected";
    };

    sock.onmessage = (ev) => {
      if (!current()) return;
      if (typeof ev.data === "string") {
        handleState(ev.data);
      } else {
        drawFrame(ev.data);
      }
    };

    sock.onclose = () => {
      if (!current()) return;
      ws = null;
      setOnline(false);
      scheduleRetry();
    };
    sock.onerror = () => {
      if (!current()) return;
      try { sock.close(); } catch (_) {}
    };
  }

  function scheduleRetry() {
    if (retryTimer !== null) return;
    retry = Math.min(retry + 1, 6);
    retryTimer = setTimeout(() => {
      retryTimer = null;
      connect();
    }, 400 * retry);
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

  /* ---------------- Step 2: control-plane banner + pause/resume ---------------- */

  function paintCP(info) {
    if (!info || typeof info !== "object") return;
    const state = String(info.state || info.cp_state || "RUNNING").toUpperCase();
    el.cpState.textContent = state;
    el.cpState.className = "";
    if (state !== "RUNNING") el.cpState.classList.add(state);
    el.cpReason.textContent = info.pause_reason ? "⏸ " + info.pause_reason : "";
    el.cpDomain.textContent = info.current_domain ? "@ " + info.current_domain : "";

    // Step 7: session-mode badge (autonomous | co-pilot | manual).
    const modeRaw = String(
      info.session_mode || (info.session && info.session.session_mode) || "autonomous"
    ).trim().toLowerCase();
    const mode = modeRaw === "co-pilot" || modeRaw === "copilot" ? "CO-PILOT"
      : (modeRaw === "manual" ? "MANUAL" : "AUTONOMOUS");
    el.cpMode.textContent = mode;
    el.cpMode.className = mode === "CO-PILOT" ? "COPILOT"
      : (mode === "MANUAL" ? "MANUAL" : "");

    // Step 7: conditional Co-Pilot Proposal Card.
    const prop = info.proposal && typeof info.proposal === "object"
      ? info.proposal : null;
    if (info.proposal_pending === true && prop) {
      const pid = String(prop.proposal_id || "");
      el.cpCard.classList.add("show");
      el.cpCardAction.textContent = String(prop.action || "");
      el.cpCardTarget.textContent = String(prop.target || prop.selector || "");
      el.cpCardDomain.textContent = prop.domain ? "@ " + String(prop.domain) : "";
      el.cpCardReason.textContent = String(prop.reason || "");
      if (pid !== currentProposalId) {
        currentProposalId = pid;
        el.cpCardMsg.textContent = "";
        el.cpCardShot.src = pid
          ? "/cp_proposal_shot?t=" + encodeURIComponent(token) +
            "&p=" + encodeURIComponent(pid)
          : "";
      }
    } else {
      el.cpCard.classList.remove("show");
      if (currentProposalId) {
        currentProposalId = "";
        el.cpCardMsg.textContent = "";
        el.cpCardShot.removeAttribute("src");
      }
    }
  }

  async function refreshCP() {
    if (!token) return;
    try {
      const res = await fetch("/cp_status?t=" + encodeURIComponent(token),
        { cache: "no-store" });
      if (!res.ok) return;
      paintCP(await res.json());
    } catch (_) {}
  }

  async function cpPost(path, body) {
    if (!token) return;
    el.cpMsg.textContent = "…";
    try {
      const res = await fetch(path + "?t=" + encodeURIComponent(token), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body || {}),
      });
      let data = null;
      try { data = await res.json(); } catch (_) {}
      if (res.ok && data) {
        paintCP(data);
        el.cpMsg.textContent = data.trusted_domain
          ? "trusted " + data.trusted_domain
          : (data.state === "RUNNING" ? "resumed" : "paused");
      } else {
        el.cpMsg.textContent = (data && (data.error || data.code)) || ("HTTP " + res.status);
      }
      refreshCP();
    } catch (err) {
      el.cpMsg.textContent = "control plane unreachable";
    }
  }

  el.cpPause.addEventListener("click", () => cpPost("/cp_pause", {
    reason: "human takeover",
  }));
  el.cpResumeTrust.addEventListener("click", () => cpPost("/cp_resume", {
    allow_current_domain: true,
    note: "resume & trust current domain",
  }));
  el.cpResumeOnly.addEventListener("click", () => cpPost("/cp_resume", {
    allow_current_domain: false,
    note: "resume only",
  }));

  async function cpDecide(decision) {
    if (!token || !currentProposalId) return;
    el.cpCardMsg.textContent = "…";
    try {
      const res = await fetch("/cp_proposal_decide?t=" + encodeURIComponent(token), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ proposal_id: currentProposalId, decision: decision }),
      });
      let data = null;
      try { data = await res.json(); } catch (_) {}
      if (res.ok && data && data.status !== "error") {
        el.cpCardMsg.textContent = decision === "approve"
          ? "approved — executing" : "rejected — blocked";
        if (decision === "approve" && data.state) {
          paintCP(data);
        }
      } else {
        el.cpCardMsg.textContent = (data && (data.error || data.code)) ||
          ("HTTP " + res.status);
      }
      refreshCP();
    } catch (err) {
      el.cpCardMsg.textContent = "control plane unreachable";
    }
  }

  el.cpCardApprove.addEventListener("click", () => cpDecide("approve"));
  el.cpCardReject.addEventListener("click", () => cpDecide("reject"));
  refreshCP();
  setInterval(refreshCP, 2000);

  connect();
})();
