# Resilience map — what self-heals, what fails fast

The factory is deliberately narrow: it retries the three failure classes that
are *not* the agent's fault (provider rate limit, upstream 502/503, timeout) and
fails fast on everything else. Anything wider turns a clear bug into a slow,
expensive mystery.

```
workflow step ──► _shared/retry_agent.sh ──► opencode run
                        │                        │
                        ├── 429 / RESOURCE_EXHAUSTED / 502 / 503 / rc=124
                        │     attempt 1 primary → 5s → attempt 2 fallback
                        │     → 12s → attempt 3 primary again
                        │
                        └── anything else: no retry (ERR_BUILD/ERR_DEPS/ERR_AUTH…)
                                    │
                              _shared/diag.py
                                    │
                     /tmp/artgen_diag.json  (merged, sanitized)
                                    │
                    TASK_RESULT summary += " [CODE=…]"  (failures only)
```

## Layers, top to bottom

| Layer | Guards | Where |
|---|---|---|
| Job | GitHub `timeout-minutes`, `if: always()` upload/report steps | workflows |
| Loop | `supervisor.sh` restarts a dead worker (max 5) and writes live session diag | `_shared/supervisor.sh` |
| Agent | retry + model fallback + taxonomy | `_shared/retry_agent.sh`, `_shared/diag.py` |
| QA | Playwright desktop+mobile, 2 repair iterations, `STATUS` file | `_shared/senior_agent.sh`, `qa_verify.py` |
| Build | Gradle gate `testDebugUnitTest assembleDebug`, 2 repairs | `_shared/android_build.sh` |
| Memory | `CONTEXT.md` written only after a verified build | `_shared/context_md.py` |
| Ops | `artheal` (5-6s, parallel checks) and `artheal --full` (ledger + backup drift + reconcile) | `~/.local/bin/artbridge.py` |

## Codes (`/tmp/artgen_diag.json`)

| Code | Retried? | First place to look |
|---|---|---|
| `ERR_RATE_LIMIT` | yes, on the fallback model | provider dashboard, `RETRY_AGENT` lines in the build log |
| `ERR_AUTH` | no | secrets (`GEMINI_API_KEY`, `APPS_SCRIPT_TOKEN`), key rotation |
| `ERR_DEPS` | no | `package.json` / `package-lock.json`, pip pins |
| `ERR_BUILD` | no | `tsc --noEmit`, Gradle `--stacktrace`, the exact file:line in the log |
| `ERR_QA` | no | `/tmp/product_work/<p>/qa_report.json`, `qa_desktop.png`, `qa_mobile.png` |
| `ERR_GPU_QUOTA` | no | Colab/Kaggle quota, `gpu-smoke.yml` |
| `ERR_TIMEOUT` | yes (2 more attempts) | stage timeout vs real work size; raise `STAGE_TIMEOUT` only for a proven need |
| `ERR_DRIVE` | no | Drive permissions, chunked download log, `callback.sh` response |
| `ERR_UNKNOWN` | no | read the sanitized `detail` (< 200 chars, URLs/tokens redacted) |

Details are always sanitized by `diag.py`: URLs become `<url>`, `token=…`
becomes `<redacted>`, long opaque IDs become `<redacted>`. The raw tail of the
last failed call is kept at `/tmp/artgen_agent_fail.log` (runner-local only,
never uploaded).

## Deliberate limits

- **Emulator testing** — `android-emulator.yml` is Experimental (workflow_dispatch
  only; requires nested KVM not present on standard GitHub runners). A red run
  there is not a factory blocker.
- **Fallback model** — the chain is primary → `FALLBACK_MODEL` → primary. If the
  fallback turns out to be unauthorised, the last attempt returns home instead of
  wasting the budget on a provider that cannot work.
- **No retry on QA failure** — a page that fails Playwright needs a code change,
  not a rerun. `retry_agent.sh` only retries the *agent call*.
- **No silent downgrade** — a missing archive, a rejected tar, or a failed
  restore always logs `INCREMENTAL_RESTORE=NONE|FAILED_*` and falls back to a
  fresh build; it never half-restores.
- **Diag is one file, ten entries** — history is capped so the file stays a
  snapshot, not a log.

## Failure playbook (2 minutes)

```bash
# what failed, which code, which model, how many attempts
python3 _shared/diag.py show

# is the stack healthy? (fast) / deep ledger + backup drift + reconcile
artheal
artheal --full

# Drive/registry truth
artcheck.py --all

# last failed agent output (runner only)
tail -40 /tmp/artgen_agent_fail.log
```

Live session zombies heal themselves (`doctor` posts `SESSION_CLOSED` for a run
that already finished). If a code stays stuck after one repair, stop the loop and
read the code — repeated identical failures mean the taxonomy is telling the
truth.

## Archiving this state

A healthy snapshot is: `main == v2-dev` on `artgen-factory`, brain deployment
pinned (`AKfycby92D…`), vault backup in sync, `artheal --full` green,
`artcheck.py --all` green, `runner.yml` blob `592791c112a7`. The resilience
files are interchangeable: copying `_shared/diag.py`, `_shared/retry_agent.sh`
and the `run_agent` wrapper into another factory repo is enough — no hidden
dependencies, no runtime installs.

_Last updated: 2026-12-10 (step 1: resilience layer) · owner: ARTGEN factory._
