---
name: bots-automation
description: Clean CLI tools, scrapers, bots and scheduled jobs — argument parsing, retry with exponential backoff and jitter, structured logging, rate limits, idempotent side effects, and testable boundaries.
---

# Bots & Automation Craft

Use this skill for CLI tools, scrapers, chat bots, crawlers, schedulers and any
job that runs unattended.

## 1. One entrypoint, explicit config

- A single `main()` with a real parser (`argparse` for Python, `node:util`
  `parseArgs` for Node). `--help` documents every flag and every env var.
- Config precedence: CLI flag > env var > config file > default. Validate once
  at startup and print the effective config (minus secrets) on `--verbose`.
- Exit codes: `0` success, `1` handled failure, `2` usage error. No bare
  `sys.exit(1)` scattered through the code.
- `--dry-run` for anything that writes. It must exercise the same code path and
  log exactly what it would do.

## 2. Structure

```
tool/
  __main__.py        # parse args -> run
  config.py          # defaults + env + validation
  client.py          # transport: HTTP/session, base URL, headers, timeouts
  core.py            # pure logic: transform, dedupe, decide
  state.py           # cursor/checkpoint persistence (json or sqlite)
  log.py             # structured logger
tests/
```

Rules: `core.py` has no I/O so it is unit-testable; `client.py` owns every
network call; `state.py` is the only module that touches the checkpoint file.

## 3. Network discipline

- One session object reused for the whole run (connection pooling, shared
  headers, `User-Agent` with a contact URL).
- Explicit timeouts everywhere: connect 5–10s, read 15–30s, total job budget.
- Retry only idempotent operations, only on 429/5xx/network errors:
  ```python
  for attempt in range(max_retries):
      try: return call()
      except Retryable as e:
          sleep = min(base * 2 ** attempt, cap) * (1 + random.random() * 0.3)
          log.warning("retry", attempt=attempt, sleep=round(sleep, 2), error=str(e))
          time.sleep(sleep)
  ```
  Max 3–5 attempts, capped backoff (e.g. 30s), and log each one.
- Honour `Retry-After`. Respect `robots.txt` for crawlers, identify yourself,
  and never exceed 1 request/second to a third-party host unless documented.
- Persist progress: after each processed item, save the cursor (`last_id`,
  `last_ts`, `offset`). A crash resumes; it does not restart from zero.

## 4. Idempotency and safety

- Every side effect keyed by a stable id (`sha256(source + external_id)`) stored
  in the state file or DB with a unique index. Re-runs must not duplicate.
- Never delete or overwrite user data as part of a "fix". Move to a
  `*.bak`/trash location and log it.
- Guard against runaway: `--max-items`, a wall-clock budget, and a hard
  per-run output cap.
- Validate scraped content before acting on it (non-empty, expected shape,
  sane size). A parser change must fail loudly, not silently emit nulls.

## 5. Logging and observability

- One structured line per event: `{"ts","level","run_id","step","msg","count","ms"}`.
- Log start (config, count of pending items), progress every N items, and a
  final summary: `processed`, `created`, `updated`, `skipped`, `failed`.
- Errors include the item id and a short reason — never the raw secret-bearing
  payload. Redact tokens, cookies and Authorization headers centrally.
- On failure, write a machine-readable `/tmp/<tool>_result.json` with
  `{"ok":false,"step":"...","error":"..."}` so CI and the parent agent can read
  the exact failure without scraping logs.

## 6. Tests and definition of done

- Unit tests for `core.py` (pure transforms) and for the retry/backoff maths
  with a fake clock or `max_retries=0`.
- One integration test against a local fake server (stdlib `http.server`) that
  returns 429 once, then 200 — proving the retry path.
- `--help`, `--dry-run` and a full run against the fake server all exit 0.
- The CLI runs unattended: no prompts, no interactive input, no infinite loop.
