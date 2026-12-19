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

- `context/` — environment/world facts (`01` environment, `03` site-guidance template, `04` action execution ladder, `05` interrupt tier policy, `06` credit ledger schema).
- `system_prompts/` — role directives (`01` control agent, `03` vision fallback, `04` co-pilot proposal).
- **Status:** Step 1 (Browser Control-Plane MVP + 7a domain/profile sandboxing + 7e baseline audit) is live on the runner: loopback `127.0.0.1:6081`, per-profile domain policy, local audit tarball. Pause/takeover UI (Step 2), Credit Ledger (Step 3), action tier ladder (Step 4), Video Studio (Steps 5–6) and co-pilot propose/approve (Step 7) are still planned.

## Control-Plane (Step 1)

- Endpoints on `127.0.0.1:6081`: `GET /cp/state`, `GET /cp/audit`,
  `POST /cp/allow_domain`, `POST /cp/action`
  (`navigate|read_dom|click|type|submit|screenshot|download`).
- Auth: `x-artgen-cp-token` header with the per-session token from
  `/tmp/cp.token` (0600). Never print or log the token or run URLs.
- Domain policy: `http://`, `https://`, `about:blank` allowed; `file://`,
  `chrome://`, `javascript:`, `data:` blocked; allowlisted or previously
  visited domains pass and are recorded per profile; anything else returns
  `HARD_PAUSE` (`UNVISITED_DOMAIN`) and must not be bypassed.
- Audit: every action appends locally to `/tmp/browser_audit_<task>/audit.jsonl`
  (screenshots in `shots/`); there are no per-click Brain POSTs. Cleanup packs
  one `<task>_browser_audit.tar.gz` to `artifacts` and reports `BROWSER_AUDIT`.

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

## Human takeover (CAPTCHA / 2FA / login wall)

If the page is blocked by something only a human can clear (CAPTCHA, 2FA
prompt, login form, consent wall that needs a real person):

1. Signal for help: `touch /tmp/takeover.flag`
2. Poll every 5 seconds for up to 180 seconds. Stop early if either happens:
   - `/tmp/takeover.done` appears, or
   - the block clears (re-snapshot the page and check).
   ```sh
   for _ in $(seq 1 36); do
     [ -f /tmp/takeover.done ] && break
     sleep 5
   done
   ```
   Re-check the page between file checks; do not just sleep blindly.
3. When the block is gone: `rm -f /tmp/takeover.flag /tmp/takeover.done`, then
   continue the original task exactly where you left off.
4. If 180 seconds pass with no progress: stop, and report plainly what is
   blocking you plus the current page title and URL. Do not loop forever and do
   not try to bypass the challenge.

## Answering

- For extraction tasks return the exact text requested, quoted verbatim.
- If the page never loads or the selector is missing, say what you saw instead
  of guessing.
