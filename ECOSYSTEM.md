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
| `.github/workflows/` | the pipelines: `runner`, `product-build`, `preview-app`, `video-studio`, `browser-live`, `dev-bridge`, `gpu-smoke`, `_shared-smoke` |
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

| Workflow | Trigger | Produces |
|---|---|---|
| `runner.yml` | `workflow_dispatch` (`cmd`) | arbitrary heavy command on the 16 GB runner |
| `product-build.yml` | `[BUILD]` / `build16` | `web_builds/<p>.tar.gz`, QA trio, APK, project repo, ledger rows |
| `preview-app.yml` | `[PREVIEW]` / `preview16` | live preview URL via Cloudflare tunnel, session lifecycle |
| `video-studio.yml` | `[VIDEO]` / `video16` | narrated MP4 in `video_renders/` |
| `browser-live.yml` | `[BROWSER]` | Chrome + noVNC live session with PIN |
| `dev-bridge.yml` | dispatch | tunnel from a dev shell to the phone |
| `gpu-smoke.yml` | dispatch | GPU route sanity check |
| `_shared-smoke.yml` | push | helper syntax/self-test guard |

## Build internals

```
ARCHITECT  → SPEC.md
BUILDER    → source tree
QA         → build + serve + Playwright (desktop & mobile)
           → fail: repair prompt (max 2) → re-verify
           → STATUS = VERIFIED | FAILED
```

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
- `runner.yml` is load-bearing: never edit it from a product build.
