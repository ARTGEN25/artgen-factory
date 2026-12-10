---
name: qa-verifier
description: Mandatory verification checklist for every build — install, build/typecheck, unit tests, live HTTP, Playwright desktop+mobile checks (console, pageerror, visible text, WebGL canvas for 3D), and a bounded fix loop. Not optional.
---

# QA Verifier

No build is "done" until this checklist passes on the machine that produced it.
Run it yourself, read the actual errors, fix, and re-run. Maximum 2 repair
iterations, then report the blocker with the exact command and the first error
line — never claim success.

## 1. Static gate

1. Install deterministically: `npm install` (or `npm ci` when a lockfile
   exists) / `pip install -r requirements.txt`.
2. Build or typecheck:
   - Vite/React: `npm run build`
   - TypeScript: `npx tsc --noEmit` (if `tsconfig.json`)
   - Node: `node --check` on every changed `.js`, `npm test` if present
   - Python: `python3 -m compileall -q .` and `pytest -q` if tests exist
3. A build warning about a missing asset is a failure in disguise: open the
   output and confirm every referenced file exists.

## 2. Live server gate

1. Start the app exactly as a user would (`npm run dev`, `npm start`, `uvicorn`)
   bound to `127.0.0.1:<port>`.
2. Poll up to 45s for `GET /` (or `/health`) to answer HTTP 200.
3. If it never answers, capture the last 80 lines of the server log as the
   failure reason. Do not "fix" it by switching to a static file server unless
   the project is genuinely static.
4. Always kill the process tree afterwards (`kill -TERM`, then `-KILL`),
   including child Vite/esbuild processes.

## 3. Playwright gate (`_shared/qa_verify.py`)

For every web deliverable, run:

```sh
python3 _shared/qa_verify.py --url http://127.0.0.1:3000 \
  --out-dir "$WORK_DIR" [--expect-canvas]
```

It must pass on **desktop 1280x800** and **mobile 390x844**:

- HTTP status < 400.
- Zero `console.error` entries (warnings are allowed, errors are not).
- Zero uncaught `pageerror` events.
- Visible text content longer than 40 characters.
- With `--expect-canvas`: at least one `<canvas>` with `width >= 100` and
  `height >= 100` **and** a live WebGL context.

Artifacts (`qa_desktop.png`, `qa_mobile.png`, `qa_report.json`) are the proof.
`qa_report.json` must contain `ok: true` and an empty `errors` array.

## 4. Fix loop

- Failure → read `qa_report.json` → fix the root cause (not the assertion).
- Anti-patterns that are automatic failures:
  - hiding errors by catching everything and rendering nothing;
  - removing the canvas or the text to satisfy a check;
  - adding `/* eslint-disable */`, `@ts-ignore`, or `# type: ignore`;
  - shrinking the app to a placeholder "coming soon" page.
- Re-run the entire gate after each fix: static → server → Playwright.
- Stop after 2 repairs. If still failing, write the failure report and exit
  non-zero so the pipeline records `FAILED` instead of shipping a broken app.

## MCP policy

Context7 and every other MCP server stay disabled during verification. The QA
gate must be reproducible offline: if a page needs a remote API or a docs
server to work, that is a real defect, not a missing tool.

## 5. Report

Produce, in the project root:

- `qa_report.json` — `{ok, url, errors[], desktop{...}, mobile{...}}`
- `qa_desktop.png`, `qa_mobile.png`
- a one-paragraph summary: what was built, stack, start command, port, and the
  verification result including the canvas/WebGL finding.
