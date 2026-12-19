# Docs Index

Read this file first, then open only the matching file.

- `../ECOSYSTEM.md` — fixed engine contract: persona, workflow map, read gate, isolation rules.
- `../STATE.md` — current state, last completed task, next step.
- `specs/README.md` — spec template and usage.
- `PLAYBOOK_PRODUCT_BUILD.md` — end-to-end product build playbook: measured timings, `build16`/`preview16`/`vaultsync` steps, `[BUILD]`/`[PREVIEW]` tags, 3-stage internals, artifacts, troubleshooting.
- **Agent memory moved out of this repo** → `ARTGEN25/artgen-memory`:
  `learnings/planner.md` (specs, prompt limit, HOLD/[AUTO], tests),
  `learnings/builder.md` (actions, git identity, redirects, model quota),
  `learnings/mistakes_fixed.md`, `learnings/winning_patterns.md`,
  `DRIVE_AND_LEDGER_TREE.md`, `ECOSYSTEM_FLOWCHART.md`, `sessions/`.
- `../apps/sys_digest/digest.py` — JSON system status → clean Markdown/text digest; CLI via stdin or file. Tests: `test_digest.py` (2 pytest tests).
- `../apps/hello_artgent/main.py` — `get_greeting()` (default "Hello Artgent") + `--name` argparse CLI. Tests: `test_main.py` (9 pytest tests).
- `../apps/stream-ui/` — standalone Chrome CDP stream UI: `server.py` (aiohttp, binary JPEG over WebSocket), `stream.js` (single `STREAM_URL` plug-in point), `index.html`; protocol and local-run steps in `README.md`.
- `../_shared/callback.sh` — brain POST + Drive upload/download; `list_assets` and `download_chunked` page any-size assets in ≤2MB slices (size-verified); `upload_chunked` sends resumable 1.5MiB `Content-Range` slices (profiles >2.5MB, masked) and registers the artifact.
- `../_shared/disk_clean.sh` — frees runner disk only when less than 40GB is available; otherwise prints the skip line and exits.
- `../_shared/video_audio.py` — narration → `voice.mp3` + `words.json`; optional `--bgm` mixes a ducked music bed, voice-only fallback.
- `../_shared/video_template/src/MainVideo.tsx` — Remotion composition; scenes accept `media: {type, src}` for real footage/stills behind the text.
- `../.opencode/skills/video-studio/SKILL.md` — editor rules: script, voice, storyboard, real footage, render and QA.
- `../.github/workflows/video-studio.yml` — topic → narrated MP4; prefetches `video_assets/<raw_folder>` into `public/assets/` before the agent runs.
- `../.opencode/skills/frontend-3d-design/SKILL.md` — realistic Three.js/R3F craft: PBR, 3-light setup, OrbitControls, anti-slop layout, WebGL fallback.
- `../.opencode/skills/fullstack-backend/SKILL.md` — Node/Express/FastAPI/Next + SQLite: layout, `/health`, validation, migrations, tests.
- `../.opencode/skills/bots-automation/SKILL.md` — CLI/scraper/bot craft: retry+backoff, structured logs, idempotent side effects, checkpoints.
- `../.opencode/skills/qa-verifier/SKILL.md` — mandatory gate: build/typecheck, unit tests, live server, Playwright desktop+mobile, bounded fix loop.
- `../_shared/senior_agent.sh` — 3-stage agent (`web_3d|fullstack|bot`): SPEC.md → implement → install/build/serve/Playwright with 2 repairs; packs `/tmp/<project>.tar.gz`.
- `../_shared/qa_verify.py` — Playwright gate: HTTP<400, 0 console.error, 0 pageerror, text>40, optional WebGL canvas; writes `qa_{desktop,mobile}.png` + `qa_report.json`.
- `../.github/workflows/product-build.yml` — `PRODUCT_BUILD`: 30 min, Node 22 + Python + Chromium, uploads archive to `web_builds` and QA to `qa_reports`, pushes the source to the project's private repo, syncs generic lessons, then `REGISTER_PROJECT` + `TASK_RESULT`.
- `../_shared/repo_sync.sh` — creates/updates `ARTGEN25/<project>` (private), pushes clean source + `CONTEXT.md`/`SPEC.md`/`UPDATE_PLAN.md`, prints `PROJECT_REPO_URL=`.
- `../_shared/learn.py` — turns a QA repair into deduped, generic one-line lessons (`/tmp/artgen_lessons.md`); no project names, no secrets.
- `../_shared/learn_sync.py` — clones `ARTGEN25/artgen-memory`, appends only new lessons plus one session row for a verified build, commits and pushes (best-effort, never fails a build).
- `../.github/workflows/pipeline-smoke.yml` — zero-LLM canary for `repo_sync.sh` + `learn.py` + `learn_sync.py` against `ARTGEN25/artgen-pipeline-smoke`.
- `../_shared/context_md.py` — project `CONTEXT.md` (stack, entrypoints, preview contract, QA, changelog) written before packing.
- `../_shared/preview_boot.sh` — Auto-Preview boot: `artgen.run.json` or stack auto-detect (static `dist/` preferred), background server, 60s HTTP wait.
- `../.github/workflows/agent.yml` — `AGENT`: 45-min budget with bounded retries, works on `agent/task-<id>`, pre-merge gate (`bash -n` + `py_compile` + runner.yml pin), squash PR merge + `v2-dev` sync, `PR_URL` report on open fallback.
- `../.github/workflows/preview-app.yml` — `PREVIEW_APP`: pull `web_builds/<project>.tar.gz`, unpack safely, boot (`BOOT_SEC`), tunnel (`CAUSE=TUNNEL_429|TUNNEL_TIMEOUT|TUNNEL_FAIL`), `SESSION_READY`/`SESSION_CLOSED` (+ `TASK_RESULT`); concurrency group is per project (`preview-app-<project>`).
- `../_shared/tunnel_mgr.sh` — Cloudflare quick-tunnel manager: hard 300s deadline, 30/60/90/120s 429 backoff, HTTP/2+IPv4 fallback, and `/tmp/tunnel_fail_cause` for the failure card.
- `../_shared/android_build.sh` — Android APK factory: `web_to_apk` (Drive archive -> npm build -> `assets/www`) and `android_apk` (agent architect/builder + Gradle repair loop), SDK bootstrap, APK validation.
- `../_shared/android_template/base/` — pinned Gradle 8.9 / AGP 8.6.1 / Kotlin 1.9.25 / compileSdk 34 starter with a `WebViewAssetLoader` shell and unit-test slot.
- `.opencode/skills/android-builder/SKILL.md` — Android rules: pinned toolchain, Material 3, pure-Kotlin testable logic, WebView asset origin.
- Incremental builds — `senior_agent.sh` restores `web_builds/<project>.tar.gz` into the work dir, Architect writes `UPDATE_PLAN.md`, Builder applies only the delta; `android_build.sh` packs clean Gradle source too.
- Context7 docs MCP — `/tmp/oc_builder_cfg.json` (`@upstash/context7-mcp`) is loaded for Architect/Builder only; QA/repair stay offline.
- `../_shared/diag.py` — error taxonomy (`OK|ERR_RATE_LIMIT|ERR_AUTH|ERR_DEPS|ERR_BUILD|ERR_QA|ERR_GPU_QUOTA|ERR_TIMEOUT|ERR_DRIVE|ERR_UNKNOWN`) + `/tmp/artgen_diag.json`; sanitized, token-free details.
- `../_shared/visual_check.py` — image/video gate (size, 300px, stddev/mean) that deletes black/white/HTML-corrupt assets before assembly.
- `../_shared/kaggle_visuals.py` — one Tesla T4 kernel: SDXL-Turbo stills (fp16, upcast VAE) + optional Blender shot; records `GPU_ROUTE`.
- `../_shared/procedural_fallback.py` — animated starfield/light-sweep clip for the both-GPU-routes-failed case.
- `../_shared/retry_agent.sh` — one agent call with 3 attempts (5s→12s), model fallback on 429/502/503/timeout, diag side file (`DIAG_CODE`, `DIAG_ATTEMPTS`, `DIAG_MODEL`).
- `../artgen.run.json` contract — `{install,build,start,port}` (+ optional `serve:"static"|"dev"`); synthesised by `senior_agent.sh` when absent; documented in `frontend-3d-design`.
- `../.opencode/skills/browser-agent/SKILL.md` — live Chrome over Playwright MCP (CDP 127.0.0.1:9222) + Steps 1–3 loopback Browser Control-Plane (`127.0.0.1:6081`, `x-artgen-cp-token`, domain policy, local audit, pause gate + `CP_PAUSED` polling on `GET /cp/state`, Credit_Ledger).
- `../.opencode/skills/browser-agent/context/` — Steps 1–3 environment facts live; later phases planning reference: site-guidance template, action execution ladder, interrupt tier policy.
- `../.opencode/skills/browser-agent/system_prompts/` — planning reference: control agent, vision fallback (Tier-3), co-pilot proposal.
- `../_shared/domain_policy.py` — Step 1 per-profile domain policy (`visited_domains.json` 0600): allowlist/visited/`about:blank` allow, blocked schemes (`file://`, `chrome://`, `javascript:`, `data:`), unknown host → `HARD_PAUSE` `UNVISITED_DOMAIN`.
- `../_shared/control_plane.py` — Steps 1–3 Browser Control-Plane server (`127.0.0.1:6081`): `GET /cp/state`, `GET /cp/audit`, `GET /cp/credits`, `POST /cp/allow_domain`, `POST /cp/action` (`navigate|read_dom|click|type|submit|screenshot|download`), `POST /cp/pause`/`/cp/resume`, `POST /cp/consume_credit`; state machine `RUNNING|PAUSED_HARD|HUMAN_TAKEOVER` with enforced `423 CP_PAUSED` action gate while paused; audit events `POLICY_PAUSE`/`HUMAN_PAUSE`/`HUMAN_RESUME`/`CREDIT_CONSUMED`/`CREDIT_EXHAUSTED`; bearer `x-artgen-cp-token`, local JSONL audit + screenshots, `pack_audit` tarball/summary CLI; `/tmp/takeover.flag`/`.done` compatibility.
- `../_shared/cp_ledger.py` — Step 3 Credit Ledger client: `get_ledger(site_name=None)` via GET `credit_ledger`, `pick_available_site(preferred_sites)` (skips `EXHAUSTED`/`DISABLED`), `consume_credit(site_name, amount=1)` atomic check-and-increment via `callback.sh post` (`CREDIT_LEDGER_USE`) and `upsert_credit(...)` (`CREDIT_LEDGER_UPSERT`); local/mock JSON backend via `CP_LEDGER_BACKEND_FILE` for deterministic tests.
- `../.github/workflows/browser-live.yml` — Steps 1–3 `BROWSER_LIVE`: inputs `task_id, prompt, profile_name, session_mode, allowed_domains`; chunked profile restore/save, control-plane boot/probe (bounded `ttl_sec=20400` watchdog), live `chrome_ui.py` pause/resume/banner + `browser_save.sh --snapshot`, audit tarball upload to `artifacts`, `BROWSER_AUDIT` + `SESSION_CLOSED` + `TASK_RESULT`; `test_browser_step1.py` 4/0 + `test_browser_step2.py` 4/0 + `test_browser_step3.py` 4/0.
- `../_shared/test_browser_step1.py` — deterministic Step 1 tests: domain policy, control-plane auth/hard-pause/allow/audit/pack, 3.4MB `upload_chunked` mock with masking, static contracts.
- `../_shared/test_browser_step2.py` — deterministic Step 2 tests: enforced 423 `CP_PAUSED` gate, human/policy pause transitions, resume trust-domain persistence in `visited_domains.json`, audit sequence, `chrome_ui.py` token-protected `/cp_pause`/`/cp_resume` proxy + non-blocking `--snapshot` trigger, live-safe `browser_save.sh --snapshot` archive (no Singleton/Cache), static TTL/skill contracts.
- `../_shared/test_browser_step3.py` — deterministic Step 3 tests: local JSON ledger backend pick/skip exhausted+disabled/consume-to-limit/rollover, CP `/cp/credits` auth + `/cp/consume_credit` `CREDIT_CONSUMED`/`CREDIT_EXHAUSTED` audit and 409 denials, callback.sh `ERR_BUSY` retry + GET/upsert forwarding, static contracts.
- `../.opencode/skills/video-studio/context/02_VIDEO_ASSET_SOURCING_CONTEXT.md` + `../.opencode/skills/video-studio/system_prompts/02_VIDEO_ASSET_SOURCING_SYSTEM_PROMPT.md` — planning reference: cache → credit ledger → free web AI → stock → procedural sourcing order.
