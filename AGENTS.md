# ARTGEN Factory — Agent Rules

This repo is the **fixed engine** (see `ECOSYSTEM.md`). Product code and project
memory never live here.

## Read gate (do this before anything else)

Read, in order:

1. `ECOSYSTEM.md` + `AGENTS.md`
2. `STATE.md` + `docs/INDEX.md`
3. exactly **one** matching `.opencode/skills/<skill>/SKILL.md`
4. `artgen-memory/learnings/mistakes_fixed.md` (+ `winning_patterns.md` when designing)
5. only for an upgrade: the **current** project's `CONTEXT.md`

Everything else is out of bounds: other projects' `CONTEXT.md`, `apps/`
directories of products, unrelated Drive archives, old session notes.

## Workflow

1. `git pull --rebase` before starting work.
2. Keep changes inside `_shared/`, `.github/workflows/`, `.opencode/skills/`,
   `docs/`, or the root engine docs.
3. Update `STATE.md` (truth now) and `docs/INDEX.md` (where to look next), then
   commit and push after every task.

## Never

- Never add product source, `CONTEXT.md`/`SPEC.md`/`CHANGELOG.md`, QA
  screenshots or screenshots of apps to this repo.
- Never add project-specific lessons here — generic lessons go to
  `ARTGEN25/artgen-memory`.
- Never edit `runner.yml` from a product build.
- Never print, log, or commit secrets (`.env`, keys, tokens, Script
  Properties). Use GitHub Secrets and `::add-mask::`.

## Execution

- Headless runs: max 3 fix attempts, then stop and report the blocker with a
  `diag.py` code.
- Always `actions/checkout@v7` and `actions/setup-python@v7` (Node 24 native).
- Set `git config user.name/user.email` before any headless `opencode run`.
- Keep Cloud Shell light: no heavy builds or large installs in `$HOME`.

## Auto-learning

After a QA repair loop fixes a bug, append **one generic line** to
`artgen-memory/learnings/mistakes_fixed.md`:

```
- **<symptom>** → <cause> → <fix>.
```

No project names, no paths, no secrets. `product-build.yml` does this
automatically from `_shared/learn.py`; do it by hand only when the pipeline
could not classify the failure.

## IRONCLAD — bridge & Drive system files are never deleted by automation

Bridge files (`workspace-bridge`, Apps Script `.gs`/`.js` projects, Spreadsheets,
Drive system folders, `artgen-gateway`, `runner.yml`) are **never** deleted,
trashed or wiped by any automated cleanup, script, reset or "clean slate".

Automated cleanup is strictly restricted to:

1. `/tmp` on the 16GB VM runner (ephemeral build scratch).
2. Ephemeral project temp files inside a disposable checkout.
3. Plain project output artifacts under `04_DATA_OUTPUTS/` — never a document,
   spreadsheet, or Apps Script project.

Any Drive or bridge file removal requires **explicit manual user action**. A
cleanup helper must hard-block (throw) on the script id,
`application/vnd.google-apps.script`, `application/vnd.google-apps.spreadsheet`,
and every configured folder/sheet/doc id — see `v2AssertSafeToTrash_` in
`workspace-bridge/src/SessionV2.js`. Never blind-wipe `01_PLANS_DOCS`,
`02_AGENT_WORK` or `03_LOGS_ARCHIVE`.
