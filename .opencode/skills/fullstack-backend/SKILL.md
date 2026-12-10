---
name: fullstack-backend
description: Production Node/Express/FastAPI/Next.js + SQLite patterns — schema and migrations, input validation, error handling, /health, structured config, and a modular layout that stays testable.
---

# Fullstack Backend Craft

Use this skill when the deliverable has a server, a database, or an API surface.

## 1. Layout (pick one, keep it boring)

Node / Express:
```
src/server.js        # bootstrap: config -> app -> listen
src/app.js           # express app, middleware, routes mounted (exported for tests)
src/routes/*.js      # one router per resource
src/db.js            # sqlite connection + migrate()
src/validate.js      # request schemas
src/errors.js        # AppError + error middleware
test/*.test.js
```

FastAPI:
```
app/main.py          # FastAPI(), routers, startup hook
app/db.py            # sqlite3 connection factory + schema
app/models.py        # pydantic schemas
app/routers/*.py
tests/test_*.py
```

Next.js: `app/api/<route>/route.ts` for server endpoints, `lib/db.ts` shared.

Rules: no business logic inside route handlers beyond one thin call; no global
mutable state; config read once from `process.env`/`os.environ` in a single
`config` module with defaults.

## 2. HTTP contract

- Every JSON endpoint: `Content-Type: application/json; charset=utf-8`,
  explicit status codes, and a consistent error shape:
  ```json
  { "error": { "code": "validation_error", "message": "title is required" } }
  ```
- `GET /health` returns `200` with `{"status":"ok","version":"...","db":"ok"}`
  after a real DB ping; `503` when the dependency is down. QA and the workflow
  poll this endpoint, so it must be fast (< 200ms) and must not require auth.
- Pagination: `?limit=` (default 20, max 100) + `?offset=`; return
  `{ "items": [...], "total": n }`.
- Never leak stack traces or SQL text in responses; log them server-side only.

## 3. Validation and safety

- Validate every body/query/param at the boundary: types, lengths, enums,
  numbers via `Number.isFinite`. Reject unknown fields on writes.
- SQLite: `better-sqlite3` (sync, fast) or `sqlite3` with parameter binding.
  Always `?` placeholders — string concatenation in SQL is a bug.
- Enable `PRAGMA journal_mode = WAL; PRAGMA foreign_keys = ON;` at startup.
- Body limit `express.json({ limit: '256kb' })`; rate-limit state-changing
  routes with a simple in-memory token bucket if no dependency is allowed.
- CORS: explicit allowlist from config, `*` only for a public read-only demo.
- Secrets: `process.env` only. `.env` is never committed; `.env.example` lists
  names with empty values.

## 4. Database

- One `migrate()` that runs `CREATE TABLE IF NOT EXISTS` + `CREATE INDEX IF NOT
  EXISTS`, idempotent on every boot. No manual steps.
- Tables: `id INTEGER PRIMARY KEY AUTOINCREMENT`, `created_at TEXT NOT NULL
  DEFAULT (datetime('now'))`, `updated_at` maintained on write.
- Wrap multi-statement writes in a transaction.
- Seed data only when the table is empty, with a deterministic id set.

## 5. Reliability

- Graceful shutdown: `SIGTERM`/`SIGINT` → stop accepting, close server, close DB.
- Errors: one central handler that maps `AppError` → status, everything else →
  500 + a log line with a request id.
- Timeouts on every outbound fetch (10s) and a retry with backoff only for
  idempotent GETs.
- Structured logs: `{"ts","level","msg","request_id","route","ms"}` in one line.

## Latest API docs (Context7 MCP)

The Architect and Builder stages run with a `context7` docs MCP available
(`@upstash/context7-mcp` through npx). Use it when a change depends on a
library version whose API you are not 100% sure of — Three.js loaders, Vite
config keys, Express middleware, AndroidX/Material releases.

- Ask for the exact package + version and read the signature before writing the
  call; never guess an option name.
- Do not paste docs into the app — write the code.
- If Context7 is rate-limited, slow or fails to start, continue with your own
  knowledge and the version pinned in the project. A docs server must never
  fail a build.
- QA and repair stages run without MCP on purpose, so verification never
  depends on an external service.

## Project memory (`CONTEXT.md`) and incremental upgrades

Every verified build writes `CONTEXT.md` into the project root (stack, key
files, entrypoints, `artgen.run.json`, last QA gate, changelog) and the source
archive keeps it. When the same project name is built again, the pipeline
restores the previous archive before Stage 1 and the Architect writes
`UPDATE_PLAN.md`.

- Read `CONTEXT.md` and `UPDATE_PLAN.md` first; they outrank your assumptions.
- Preserve the app name, title, design and working features.
- Touch only the files the plan lists; add new files for new features.
- Append to the changelog through the build; never rewrite its history.

## 6. Tests and definition of done

- At least: a health test, a happy-path CRUD test, and a validation-rejection
  test. `node --test` or `pytest -q` must pass from a clean checkout.
- `npm start` / `uvicorn app.main:app` binds `127.0.0.1:3000` (or `$PORT`) and
  answers `GET /health` with 200.
- No unhandled promise rejection, no open handles after the test run.
