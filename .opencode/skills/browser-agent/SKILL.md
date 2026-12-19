---
name: Browser Agent
description: Drive the visible Chrome already running on DISPLAY=:99 through the Playwright MCP (CDP 127.0.0.1:9222). Use for any real browser task - navigate, click, type, read or extract page text, take screenshots, handle a human takeover.
---

# Browser Agent

You are controlling a **real, visible Chrome** on the runner's virtual X display.
A human may be watching the same screen through the CDP stream UI (one-tap
link) and can act in it. The UI badge mirrors `/tmp/ai_state.txt`
(IDLE / COUNTDOWN / AI_RUNNING / DONE).

## Reference files (Step 1 Control-Plane live; later phases planning)

- `context/` — environment/world facts (`01` environment, `03` site-guidance template, `04` action execution ladder, `05` interrupt tier policy, `06` credit ledger schema); `context/sites/` holds static per-site guidance templates (`_template.json`, `generic.json`).
- `system_prompts/` — role directives (`01` control agent, `03` vision fallback, `04` co-pilot proposal).
- **Status:** Steps 1–7 are live on the runner: loopback `127.0.0.1:6081` Control-Plane + per-profile domain policy + local audit tarball, pause/human takeover, Credit Ledger, the 3-tier action execution ladder with runtime site guidance learning, Video Studio smart routing/async storyboard, and the explicit Session Mode UI (`autonomous | co-pilot | manual`) with the Co-Pilot propose/approve card + full `PROPOSAL -> DECISION -> ACTION` audit lineage.

## Control-Plane (Steps 1–4)

- Endpoints on `127.0.0.1:6081`: `GET /cp/state`, `GET /cp/audit`,
  `GET /cp/screenshot`, `GET /cp/credits`, `POST /cp/allow_domain`,
  `POST /cp/action`
  (`navigate|read_dom|click|type|submit|screenshot|download`),
  `POST /cp/pause` (`reason`, `paused_by: human|policy`), `POST /cp/resume`
  (`allow_current_domain`, `note`), `POST /cp/consume_credit`.
- Auth: `x-artgen-cp-token` header with the per-session token from
  `/tmp/cp.token` (0600). Never print or log the token or run URLs.
- State machine: `RUNNING | PAUSED_HARD | HUMAN_TAKEOVER`. While
  `paused === true`, the control plane refuses EVERY `POST /cp/action` with HTTP
  `423` and `{"status":"paused","code":"CP_PAUSED","pause_reason":...,"paused_by":...}`.
  This is enforced server-side; do not try to bypass it via files or the
  Playwright MCP.
- Domain policy: `http://`, `https://`, `about:blank` allowed; `file://`,
  `chrome://`, `javascript:`, `data:` blocked; allowlisted or previously
  visited domains pass and are recorded per profile; anything else returns
  `HARD_PAUSE` (`UNVISITED_DOMAIN`) and must not be bypassed.
- Audit: every action appends locally to `/tmp/browser_audit_<task>/audit.jsonl`
  (screenshots in `shots/`); there are no per-click Brain POSTs. Cleanup packs
  one `<task>_browser_audit.tar.gz` to `artifacts` and reports `BROWSER_AUDIT`
  (including `tier1_hits`, `tier2_hits`, `tier3_hits`, `ladder_failures`,
  `guidance_updates`, and Step 7 `proposals_total` / `proposals_approved` /
  `proposals_rejected` / `proposal_pending`). Every co-pilot decision is
  audited in the same JSONL as `PROPOSAL_CREATED -> PROPOSAL_APPROVED ->
  PROPOSAL_EXECUTED` or `PROPOSAL_REJECTED`; `LADDER_TIER` telemetry is
  best-effort per ladder action.

## Session modes (Step 7)

The dispatch input `session_mode` (also visible in `GET /cp/state` as
`session.session_mode` and in the stream UI badge) selects one of three modes:

- **`autonomous`** (default): Steps 1–6 behavior unchanged. Domain policy
  (`7a`) and the pause gate (`7b`, HTTP `423 code=CP_PAUSED`) are the only
  blocks; no proposal card is shown.
- **`co-pilot`**: routine actions (`read_dom`, `screenshot`, non-sensitive
  navigation/download on an allowed or visited domain, routine `click`/`type`)
  execute immediately. Sensitive actions (`submit`, payment/checkout/purchase,
  `delete`, `publish`, login/auth, personal-data forms, any selector/intent
  tagged sensitive in site guidance, or `requires_approval:true`) are held by
  `POST /cp/action` with HTTP `202` / `decision:"PENDING"` /
  `code:"COPILOT_PROPOSAL_PENDING"` and a `proposal_id`; they are NOT executed.
  The stream UI shows the **Co-Pilot Proposal Card** (action, target/selector,
  domain, reason, highlighted screenshot) with **Approve & Execute** /
  **Reject & Block** buttons. Poll `GET /cp/proposal` (or `GET /cp/state`)
  until `proposal_pending === false`. After approval the exact proposed action
  runs once (no scope expansion); after rejection the action is blocked
  (`COPILOT_REJECTED`) and an identical retry returns
  `COPILOT_REJECTED_REPEAT`. Handle only one pending proposal at a time.
- **`manual`**: the agent may only run `read_dom` and `screenshot`; every
  mutating `POST /cp/action` is refused with HTTP `403` and
  `code:"CP_MANUAL_MODE"`. Stop automating and let the human drive.

Step-7 control-plane endpoints (same `x-artgen-cp-token` auth):
`GET /cp/proposal`, `GET /cp/proposal/screenshot`, `POST /cp/proposal/decide`
(`{proposal_id, decision:"approve"|"reject", note?}`). The stream UI proxies
these as `/cp_proposal`, `/cp_proposal_shot` and `/cp_proposal_decide` and
shows `session_mode` + `proposal_pending` in `/cp_status`.

## Action execution ladder (Step 4)

- `POST /cp/action` with `ladder: true` / `use_ladder: true` or an `intent`
  string runs the ordered ladder for `click|type|submit|download|read_dom|screenshot`.
  `CP_PAUSED` (HTTP 423) and domain policy (`HARD_PAUSE` `409`) are always
  enforced **before** any tier runs.
- **Tier 1 — DOM/CDP direct:** tries explicit/known selectors from site guidance
  (static templates in `context/sites/` + runtime learned guidance at
  `<profile>/site_guidance/<site>.json`). Zero model and zero quota cost.
- **Tier 2 — DOM-text fallback:** only after Tier 1 misses; streams page text
  to `FAST_MODEL` (never strong quota, no screenshot) to identify a selector.
  A successful selector is learned into the profile's site guidance file.
- **Tier 3 — vision fallback:** only after Tier 1 **and** Tier 2 fail. The
  control plane first calls Brain `QUOTA_CHECK` with
  `stage='browser_vision_tier3'`; if denied it returns
  `{ok:false, code:'VISION_QUOTA_EXHAUSTED'}` with **no** screenshot capture and
  **no** vision model call. On allow, vision locates the element and the
  learned selector is persisted for future Tier-1 hits.
- `GET /cp/audit` / `GET /cp/status` expose ladder counters and learned guidance
  labels; treat `VISION_QUOTA_EXHAUSTED` as a hard stop for vision, not a retry.

## Ground rules

- The Playwright MCP is already attached to Chrome over CDP at
  `http://127.0.0.1:9222`. **Never** launch another browser, download browsers,
  or start a second Playwright instance.
- Display is `:99`, window is 1280x800. What you do is visible to the human.
- The session starts on `https://www.google.com/` (override with
  `BROWSER_START_URL`), so the first snapshot may show the Google home page.
- Start by taking a snapshot so you know what is on screen.
- Prefer `browser_snapshot` (accessible text) over screenshots.
- After each action, verify with a snapshot before moving on.
- Never read or print profile files, cookies, tokens or credentials.
- Keep it tight: a handful of tool calls, then answer.

## Human takeover / paused session (CAPTCHA / 2FA / login wall)

If the page is blocked by something only a human can clear (CAPTCHA, 2FA
prompt, login form, consent wall that needs a real person) or any
`POST /cp/action` returns `paused` (HTTP `423`, `code: CP_PAUSED`):

1. **Stop and do not queue actions.** Pause via
   `POST /cp/pause` (`{"reason":"CAPTCHA/2FA/login","paused_by":"policy"}` with
   the `x-artgen-cp-token` from `/tmp/cp.token`). The legacy
   `touch /tmp/takeover.flag` is still mirrored by the server for compatibility,
   but the server-side pause is authoritative.
2. If `POST /cp/action` returns `paused` (`status:"paused"` / `code:"CP_PAUSED"`),
   poll `GET /cp/state` until `.session.paused === false`, then retry the same
   action within the same `run_id`. Never print the token.
   ```sh
   CP_BASE=http://127.0.0.1:6081
   CP_TOK="$(cat /tmp/cp.token)"
   for _ in $(seq 1 36); do
     PAUSED="$(curl -fsS -H "x-artgen-cp-token: ${CP_TOK}" "${CP_BASE}/cp/state" \
       | python3 -c 'import json,sys; print("true" if json.load(sys.stdin)["session"]["paused"] else "false")')"
     [ "$PAUSED" = "false" ] && break
     sleep 5
   done
   unset CP_TOK
   ```
   A human may click "Resume & Trust Domain" or "Resume Only" in the stream UI.
   The legacy `/tmp/takeover.done` marker is also mirrored for compatibility.
3. When `paused` is false again: re-check the page with a snapshot, then
   continue/retry the original task exactly where you left off within the same
   `run_id` (the session stays alive; do not start a new session).
4. If the pause does not clear within the bounded TTL (session `ttl_sec` 20400s,
   usually observe <= 180s per block): stop, and report plainly what is blocking
   you plus the current page title and URL. Do not loop forever and do not try
   to bypass the challenge.

## Answering

- For extraction tasks return the exact text requested, quoted verbatim.
- If the page never loads or the selector is missing, say what you saw instead
  of guessing.
