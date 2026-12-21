# ECOSYSTEM — ARTGEN Factory is a fixed engine

This repository is **infrastructure**. It is the engine, the persona and the
guardrails of every ARTGEN build. It changes only when the ARTGEN system itself
is upgraded — never because a product is being built.

## What lives here (and nothing else)

| Path | Purpose |
|---|---|
| `ECOSYSTEM.md` | this contract: persona, workflows, read gate, prohibitions |
| `AGENTS.md` | the short rule sheet every agent obeys |
| `.opencode/skills/` | fixed domain playbooks (`frontend-3d-design`, `fullstack-backend`, `bots-automation`, `android-builder`, `qa-verifier`, `video-studio`, `browser-agent`) |
| `_shared/` | execution helpers: agent stages, Drive/brain callback, QA, visuals, android, diag |
| `.github/workflows/` | the pipelines: `runner`, `product-build`, `preview-app`, `video-studio`, `browser-live`, `dev-bridge`, `gpu-smoke`, `_shared-smoke`, plus the guards `factory-guard` and `pipeline-smoke` |
| `docs/` | engine documentation (`INDEX.md`, product-build playbook, resilience) |
| `STATE.md` | what is true about the engine right now |

## The hard rule

> **Never write user project code or project memory into this repository.**

No generated app source, no `CONTEXT.md`/`SPEC.md`/`CHANGELOG.md` for a
product, no `apps/<product>/` folders, no QA screenshots, no session notes.
Product work happens on the runner in `/tmp/product_work/<project>` and lands
in Drive plus `ARTGEN25/<project>`.

## Second hard rule — bridge & Drive system files are untouchable

`workspace-bridge`, Apps Script projects, Spreadsheets (hub + ledger), Drive
system folders (`ARTGEN_OS`, `00_LEDGER`, `01_PLANS_DOCS`, `02_AGENT_WORK`,
`03_LOGS_ARCHIVE`), `artgen-gateway` and `runner.yml` are **never** deleted,
trashed or wiped by automation.

Automated cleanup is limited to `/tmp` on the 16GB VM and ephemeral project temp
files. Any Drive or bridge file deletion is a **manual, explicit user action**.
Cleanup code must call a hard guard (`v2AssertSafeToTrash_`) before every trash
and must never sweep a system folder. Losing the bridge means losing intake,
dispatch and every callback — treat it like production infrastructure.

## Read gate (agents start here, and only here)

Before touching a task, read exactly:

1. `ECOSYSTEM.md` (this file) and `AGENTS.md`.
2. `STATE.md` and `docs/INDEX.md` — current truth + where to look.
3. **One** matching skill: `.opencode/skills/<skill>/SKILL.md`
   (`web_3d → frontend-3d-design`, `fullstack → fullstack-backend`,
   `bot → bots-automation`, `android → android-builder`, plus `qa-verifier`).
4. `artgen-memory/learnings/mistakes_fixed.md`
   (and `winning_patterns.md` while designing).
5. For an **upgrade only**: the current project's own `CONTEXT.md`.

Blocked by default: other projects' `CONTEXT.md`, `apps/`, unrelated Drive
archives, old session notes, and any repo outside this read set. This is the
mixing barrier — respect it even when a shortcut looks convenient.

## Workflow map

Nothing dispatches itself: the brain owns every dispatch. A human writes in
Gemini chat, on a Google Calendar event, in Google Tasks, or from Cloud Shell;
the brain's `calendarWatchdog` (every 5 minutes) ingests Calendar + Tasks, the
Vercel gateway (`artgen-gateway`) authenticates and allow-lists the action, and
the brain's `processQueueBatch_` triggers GitHub. Results come back only through
`_shared/callback.sh` → `TASK_RESULT`.

| Workflow | Dispatched by | Produces |
|---|---|---|
| `runner.yml` | brain `CMD` or `gh workflow run` | arbitrary heavy command on the 16 GB runner (10-minute job) |
| `agent.yml` | brain `AGENT` | coding agent on the repo, 45-minute job, 2 bounded attempts with model fallback (split out of `runner.yml` after run 49449909827 died at the shared 10-minute cap) |
| `product-build.yml` | brain `[BUILD]` | `web_builds/<p>.tar.gz`, QA trio, APK, project repo, ledger rows |
| `preview-app.yml` | brain `[PREVIEW]` (waits for that project's build) | live preview URL via Cloudflare tunnel, honest session verdict |
| `video-studio.yml` | brain `[VIDEO]` | narrated MP4 in `video_renders/` |
| `browser-live.yml` | brain `[BROWSER]` (one live session at a time) | Chrome + noVNC live session with PIN |
| `dev-bridge.yml` | brain `DEV_BRIDGE` | tunnel from a dev shell to the phone |
| `gpu-smoke.yml` | manual dispatch | GPU route sanity check |
| `_shared-smoke.yml` | manual dispatch | helper self-test (disk, tunnel, direct upload, callback) |
| `factory-guard.yml` | every push to `main`/`v2-dev` (manual dispatch) | `runner.yml` blob pin, `bash -n`, `py_compile`, `main == v2-dev` (60s async-sync grace) |
| `pipeline-smoke.yml` | manual dispatch | end-to-end dispatch → callback probe |

## Build internals

```
ARCHITECT  → SPEC.md
BUILDER    → source tree
QA         → build + serve + Playwright (desktop & mobile)
           → fail: repair prompt (max 2) → re-verify
           → STATUS = VERIFIED | PARTIAL | FAILED
```

`VERIFIED`/`PARTIAL`/`FAILED` is reported as-is; nothing upgrades a report on the
way out. A preview session reports success only when the app booted, the URL was
announced, and the process stayed alive — otherwise `FAILED [CODE=ERR_PREVIEW]`.
A `VERIFIED` build unblocks that project's waiting `[PREVIEW]` automatically; a
failed build cancels it with the reason on the Calendar event.

Project memory is written by `_shared/context_md.py` **before** packing, so the
next incremental run can upgrade instead of regenerate. The archive in Drive is
the hand-off; `artgen.run.json` is the boot contract.

## Isolation contract

- One project = one private repo `ARTGEN25/<project>` holding code plus
  `CONTEXT.md`, `SPEC.md`, `UPDATE_PLAN.md`, `CHANGELOG.md`.
- A new project never reads a sibling project's `CONTEXT.md`.
- Cross-project learning happens only through `artgen-memory/learnings/`, in
  generic one-line form.
- Scratch (brainstorms, QA logs, debug notes) lives in `/tmp/session_<id>/` or
  `04_DATA_OUTPUTS/qa_reports/` and is disposable.

## Upgrade protocol (changing the engine)

1. `git pull --rebase` and read `STATE.md` + `docs/INDEX.md`.
2. Change only `_shared/`, `.github/workflows/`, `.opencode/skills/`, or docs.
3. Prove it with a real dispatch (`build16`, `preview16`, `video16`) — a green
   unit test is not proof of an end-to-end pipeline.
4. Update `STATE.md` + `docs/INDEX.md`, push, and record the run id.

## Safety

- Secrets only in GitHub Secrets / Script Properties. Never printed, never
  committed, always masked in CI output.
- Pin the Apps Script deployment id; deploy to it, never create a new one per
  change.
- Actions stay on Node 24: `actions/checkout@v7`, `actions/setup-python@v7`.
- `factory-guard.yml` pins the `runner.yml` blob SHA and fails on shell/Python
  syntax errors or when `main` and `v2-dev` drift apart.
- `runner.yml` is load-bearing: never edit it from a product build.
