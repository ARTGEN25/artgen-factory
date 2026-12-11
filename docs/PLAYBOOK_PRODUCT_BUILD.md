# PLAYBOOK — Product Build (scratch se live web app)

Yeh document batata hai ki `build16` / `preview16` pipeline kaise kaam karta hai,
kitna time lagta hai, aur aap khud step-by-step kya karein. Sab commands
Cloud Shell (`~/ARTGEN`) se chalte hain.

---

## 0. Ek nazar mein

```
brief (text)
   │
   ▼
build16 ──► GitHub runner (16 GB, ubuntu-latest)
   │            │
   │            ├─ Stage 1 ARCHITECT  -> SPEC.md
   │            ├─ Stage 2 BUILDER    -> poora source tree
   │            └─ Stage 3 QA         -> install/build/serve + Playwright
   │                                   (fail ho to repair loop, max 2)
   ▼
Drive  web_builds/<project>.tar.gz   +  qa_reports/<project>_qa_*.png
       Projects_Index row VERIFIED
       │
       ▼
preview16 ──► archive pull -> install/build -> static dist -> Cloudflare tunnel
             SESSION_READY mode=PREVIEW_APP -> clickable Preview URL
```

Do alag workflows hain:

| Workflow | Kaam | Typical time |
|---|---|---|
| `product-build.yml` | scratch se app likhna + QA | **~18 min** (30 min cap) |
| `preview-app.yml` | bane hue app ko live serve karna | **~35 s** |

---

## 1. Measured timings (asli run se, 2026-12-10)

### `build16 solar-3d-lab web_3d "…"` — run 48483663044

| Step | Time |
|---|---|
| Job spin-up + checkout + Python/Node | ~4 s |
| Playwright Chromium install (cached browsers) | 21 s |
| opencode install | 2 s |
| **Stage 1 — Architect** (`SPEC.md`, 5.2 KB) | **58 s** |
| **Stage 2 — Builder** (7 source files, ~5.2k lines) | 15 min (stage cap) |
| **Stage 3 — static gate** (`npm install` + `npm run build` + `compileall`) | 3 s |
| Server boot (`npm run dev` on 127.0.0.1:3000) | 1 s |
| Playwright QA (desktop 1280×800 + mobile 390×844) | 15 s |
| Archive + Drive upload + QA upload + register | ~40 s |
| **Total job** | **18 m 28 s** |

Repair loop 0 baar chala (QA first attempt mein pass). Agar QA fail hota hai to
har repair ~2–4 min leta hai, isliye 30-min job cap ke andar 1 repair aaram se
aa jata hai.

### `preview16 solar-3d-lab` — run 48501728512

| Step | Time |
|---|---|
| Job spin-up + checkout | ~5 s |
| Archive download (3,677,138 B, chunked) + unpack | 14 s |
| `npm install` + `npm run build` + static serve | 6 s |
| Cloudflare tunnel | 4 s |
| `SESSION_READY` (URL announce) | 3 s |
| **Total: command se live URL tak** | **~32 s** |

Pehla preview run 1 m 30 s laga (tunnel retry + thanda npm cache) — normal.

### `vaultsync solar-3d-lab` — ~10 s
3.6 MB / 3 chunks, 23 files extracted.

---

## 2. One-time setup (agar naya machine)

```bash
# 1) secrets (kabhi repo mein commit na karein)
#    ~/.artgen_secrets: APPS_SCRIPT_URL, APPS_SCRIPT_TOKEN, VERCEL_URL
source ~/.artgen_secrets

# 2) thin client + aliases
ls ~/.local/bin/artbridge.py                 # preview16, build16, vaultsync
grep -A30 'ARTGEN SIDE-B' ~/.bashrc          # build16/preview16/vaultsync wrappers

# 3) health
artheal          # 0 failures chahiye
artcheck.py --all
```

GitHub repo secrets (`ARTGEN25/artgen-factory`): `APPS_SCRIPT_URL`,
`APPS_SCRIPT_TOKEN`, `GEMINI_API_KEY`, `ARTGEN_PAT`. `ARTGEN_PAT` per-project
private repo (`ARTGEN25/<project>`) banata/push karta hai aur generic learnings
`ARTGEN25/artgen-memory` mein sync karta hai; na ho to dono steps cleanly skip
hote hain (Drive archive primary rehta hai).

---

## 3. Step-by-step: naya app banao

### Step 1 — brief likho
Ek paragraph mein: kya banana hai, kaunsa stack, kaunse interactions, mobile
behaviour. Jitna concrete, utna accha.

```bash
build16 "gravity-lab" web_3d "Build a sleek 3D gravity simulator with Three.js \
  (Vite + vanilla JS): procedural planets, orbit rings, clickable info drawer, \
  responsive mobile HUD."
```

`build16 <project_name> <web_3d|fullstack|bot> "<prompt>"`
- `project_name`: `A-Z a-z 0-9 _ -`, 1–64 chars (yahi Drive filename + index key hai).
- `web_3d` → 3D/visual web, `fullstack` → server+DB, `bot` → CLI/scraper.

### Step 2 — run dekho (optional)
```bash
gh run list -R ARTGEN25/artgen-factory --workflow=product-build.yml -L 3
gh run watch <run_id> -R ARTGEN25/artgen-factory --exit-status
```
Job ~18 min chalta hai. Beech mein `[senior]` lines log mein aati hain:
`STAGE: architect`, `SPEC.md ok`, `STAGE: builder`, `npm install`,
`Playwright QA: …`, `PRODUCT_STATUS=VERIFIED`.

### Step 3 — result verify karo
```bash
artstatus                     # live session
curl -s -H "x-artgen-token: $APPS_SCRIPT_TOKEN" \
  "$VERCEL_URL/api/status?action=ledger_summary&tree=0" | python3 -c "
import json,sys
d=json.load(sys.stdin)
for r in d['projects_index']['rows']:
    if r['project_id']=='gravity-lab': print(r)"
```
Expected: `status: VERIFIED`, `ref_url` = Drive archive link.

### Step 4 — preview
```bash
preview16 gravity-lab          # ~35 s
# output:
#   OK preview is live
#   preview : https://xxxx.trycloudflare.com
#   run id  : 48.........
```
Kholo, check karo, phir band karo:
```bash
stop16                         # session active: false
```

### Step 5 — source local lao
```bash
vaultsync gravity-lab          # -> ~/ARTGEN/vault/gravity-lab/
```

---

## 4. Calendar / Tasks se (bina terminal)

Google Tasks (`@default`) ya Calendar event ke title mein tag likho — sync
automatically Task_Queue mein daal deta hai:

| Tag | Matlab |
|---|---|
| `[BUILD] <brief>` | naya product build (`PRODUCT_BUILD`) |
| `[BUILD] [TYPE:fullstack] [NAME:api-lab] <brief>` | type + explicit slug |
| `[PREVIEW] solar-3d-lab` | us project ka live preview (`PREVIEW_APP`) |
| `[AGENT]`, `[CMD]`, `[BROWSER]`, `[VIDEO]` | purane modes, waise hi |

Defaults: `TYPE` = `web_3d`, `NAME` = payload se slugified.
Dry-run (kuch dispatch nahi hota):
```bash
curl -sL -G "https://script.google.com/macros/s/<PINNED_DEPLOYMENT_ID>/exec" \
  --data-urlencode "token=$APPS_SCRIPT_TOKEN" \
  --data-urlencode "action=parse_tags" \
  --data-urlencode "text=[BUILD] [TYPE:web_3d] [NAME:test-app] hello"
```

---

## 5. Andar kya hota hai (3 stages)

### Stage 1 — Architect
Input: brief + matching skill + `qa-verifier` skill.
Output: **`SPEC.md`** — overview, stack (offline-installable only), file tree,
start command + port, verification plan, top-2 risks. 120 lines se kam.

### Stage 2 — Builder
Wahi skills + SPEC. Poora tree likhta hai: real code, koi TODO/placeholder
nahi, **koi CDN `<script>` nahi** (sirf `package.json` deps), aur
`artgen.run.json` (preview contract) + Vite ke liye `allowedHosts: true`.

`artgen.run.json`:
```json
{"install":"npm install --no-audit --no-fund","build":"npm run build",
 "start":"npm run dev -- --host 0.0.0.0 --port 3000","port":3000,"serve":"static"}
```
Agar builder yeh file na banaye, `senior_agent.sh` stack dekh kar khud
synthesise kar deta hai (kabhi overwrite nahi karta).

### Stage 3 — QA + repair
1. Static gate: `npm install` (lockfile ho to `npm ci`), `npm run build`,
   `tsc --noEmit` (agar tsconfig), `python3 -m compileall`, `pytest` (agar hai).
2. Server: `npm run dev` / `npm start` / `uvicorn` / `http.server` — jo pehle
   200 de, 127.0.0.1:`$PORT` pe. 45 s tak wait.
3. `_shared/qa_verify.py`:
   - HTTP < 400
   - **0** `console.error`
   - **0** uncaught `pageerror`
   - visible text > 40 chars
   - `--expect-canvas`: canvas ≥ 100×100 **aur live WebGL context**
   - screenshots: `qa_desktop.png`, `qa_mobile.png`; report: `qa_report.json`
4. Fail → exact errors builder ko wapas, max 2 repairs, phir `FAILED` (jhooth
   nahi bolta: status `FAILED` hi jaata hai).

### Stage 3 ke baad (3-way memory)
- Source `/tmp/<project>.tar.gz` (node_modules/dist/.env/.git excluded)
- → Drive `web_builds/<project>.tar.gz`, QA files → `qa_reports/` (preview + incremental ke liye)
- → **project ka apna private repo** `ARTGEN25/<project>`: code + `CONTEXT.md` +
  `SPEC.md` + `UPDATE_PLAN.md` + `CHANGELOG.md` (`_shared/repo_sync.sh`)
- QA repair loop ne kuch fix kiya to → `_shared/learn.py` 1-line generic lesson
  banata hai → `_shared/learn_sync.py` sirf nayi lines `ARTGEN25/artgen-memory`
  mein push karta hai (+ verified build ka 1 session row)
- `REGISTER_PROJECT` → `Projects_Index`: `Repo` = project repo URL, `Ref_URL` =
  Drive link — dono ek hi row mein
- `TASK_RESULT` → `Runs_Log`

---

## 6. Preview kaise serve hota hai

`_shared/preview_boot.sh` ka order:

1. `artgen.run.json` mila → usi ke `install`/`build`/`start` chalao.
2. Warna auto-detect:
   - `package.json` + build script → `npm install` → `npm run build` →
     **static `dist/`** (ya `build/`, `out/`) `python3 -m http.server` se.
     Yeh Vite ke host-check ko bypass karta hai — tunnel host block nahi hota.
   - `package.json` + start/dev → `npm start` / `npm run dev -- --host 0.0.0.0`
   - `requirements.txt` / `app.py` / `main.py` → pip + uvicorn/python
   - `index.html` → plain static
3. 60 s tak HTTP < 400 ka wait; fail par log tail + non-zero exit.

Phir `tunnel_mgr.sh start preview <port>`, URL `::add-mask::`, `SESSION_READY`
(mode `PREVIEW_APP`), watchdog TTL 1800 s + keepalive, aur `always()` cleanup
(`SESSION_CLOSED force` + `TASK_RESULT`).

---

## 7. Sab kuch kahan milta hai

| Cheez | Location |
|---|---|
| Source archive | Drive `04_DATA_OUTPUTS/web_builds/<project>.tar.gz` |
| QA report + screenshots | Drive `04_DATA_OUTPUTS/qa_reports/<project>_qa_*` |
| Project index | `ARTGEN_Master_Ledger` → `Projects_Index` |
| Run history | `Runs_Log` sheet + `Activity_Ledger` |
| Live session | `GET /api/status?action=session` (`artstatus`) |
| Workflow logs | `gh run view <id> --log` |
| Skills | `.opencode/skills/{frontend-3d-design,fullstack-backend,bots-automation,qa-verifier}/SKILL.md` |
| Orchestrator | `_shared/senior_agent.sh` |
| QA gate | `_shared/qa_verify.py` |
| Preview boot | `_shared/preview_boot.sh` |

---

## 8. Troubleshooting

| Lakshan | Wajah | Fix |
|---|---|---|
| `PRODUCT_STATUS=FAILED`, log mein `npm install failed` | registry/network ya galat package | `gh run view --log` se exact line dekho; brief mein dependency pin karo |
| `no canvas with width>=100` | scene 0×0 (CSS height missing) | builder repair prompt style: container ko `100dvh` / explicit height |
| `N console.error entr(ies)` | asset 404 / shader error | report ke `console_errors` padho, phir repair |
| Builder `exit=124` | 15-min stage cap | tree usually complete hota hai; QA phir bhi pass kar sakta hai. Time kam karne ke liye prompt chhota karo |
| Preview: `static server did not answer` | build ne `dist/` nahi banaya | `artgen.run.json` ka `build` check karo; `npm run build` local chalao |
| Tunnel 429 / no URL | Cloudflare quick-tunnel rate limit | `tunnel_mgr.sh` khud 4 baar retry karta hai; dobara `preview16` |
| `ARTGEN_PAT not configured` / `repo-sync] skip:` | optional secret missing | ignore karo (Drive primary hai) ya secret add karo |
| `repo-sync: WARN: could not create` | PAT ko repo create scope nahi | `ARTGEN_PAT` ko `repo` scope ke saath refresh karo |
| `project_name must be 1-64 chars` | slug invalid | sirf `A-Z a-z 0-9 _ -` |
| Session stale / stuck | purana run | `stop16` (force close) |

---

## 9. Customise karna

- **Naya task type**: `.opencode/skills/<name>/SKILL.md` banao, phir
  `senior_agent.sh` ke `case "$TASK_TYPE"` aur `product-build.yml` ke
  `task_type` options mein add karo.
- **Model badalna**: `product-build.yml` ka `env.MODEL` (default
  `opencode/deepseek-v4.1-flash-free`) ya `runner.yml` ka `model` input.
- **Port**: `preview16 <project> 8080` (ya `PORT` env); `artgen.run.json` ka
  `port` sirf human start ke liye hai, preview requested port use karta hai.
- **QA sakht karna**: `_shared/qa_verify.py` mein `MIN_TEXT`, viewport sizes ya
  naye assertions add karo — dono stages automatically follow karenge.

---

## 10. Pre-flight / post-flight checklist

**Build se pehle**
- [ ] `artheal` → 0 failures
- [ ] `project_name` unique hai (`ledger_summary` → `projects_index`)
- [ ] brief mein stack + interactions + mobile likha hai

**Build ke baad**
- [ ] `Projects_Index` row `VERIFIED` + `ref_url`
- [ ] `web_builds/<project>.tar.gz` hai
- [ ] `qa_report.json` mein `ok: true`, `errors: []`
- [ ] `preview16` → HTTP 200 → `stop16` → `active: false`

---

## 11. Android APK factory (`android_apk` / `web_to_apk`)

Same `build16` command, two extra types. Output is an installable debug APK in
Drive `04_DATA_OUTPUTS/apks/<project>.apk`, registered in `Projects_Index` with
`type` = the task type and `ref_url` = the Drive link.

```bash
# wrap an existing web_builds project
build16 solar-3d-lab-apk web_to_apk "solar-3d-lab"

# native Kotlin app written by the agent
build16 focus-timer-apk android_apk "Build a clean native Kotlin Material 3 Focus Timer \
  Android app with 25-minute countdown, Start/Pause/Reset buttons, and session counter."
```

### Measured timings (2026-12-10)

| Type | Run | Time | Breakdown |
|---|---|---|---|
| `web_to_apk` | 48509629814 | **2 m 50 s** job | archive 15 s → npm+vite build 4 s → `gradlew` 1 m 47 s → upload 6 s |
| `android_apk` | 48510241079 | **9 m 27 s** job | architect 2 m 22 s → builder 4 m 46 s → verify `gradlew` 11 s → upload 8 s |

`android_apk` may also run up to two repair iterations; each is roughly one
builder pass plus a Gradle run, so budget ~15 min.

### Pinned toolchain (`_shared/android_template/base/`)

Gradle **8.9**, AGP **8.6.1**, Kotlin **1.9.25**, `compileSdk/targetSdk 34`,
`minSdk 24`, Java **17**, Material 3 + AndroidX (`appcompat`, `material`,
`webkit`, `constraintlayout`). The wrapper jar/scripts are vendored in the repo,
so no Gradle install is needed — only the JDK (workflow uses
`actions/setup-java@v4`, temurin 17) and the runner's Android SDK
(`/usr/local/lib/android/sdk`, `platforms;android-34`, `build-tools;34.0.0`,
installed on demand and only if missing).

### `web_to_apk` pipeline

1. `callback.sh download_chunked web_builds <source>.tar.gz` (source slug comes
   from the prompt, `SOURCE_PROJECT`, or the project name minus `-apk`).
2. Safe unpack (rejects `..`, absolute paths, links), `npm install`,
   `npm run build` (Vite gets `--base=./`).
3. `dist/` (or `build/`, `out/`, or a plain `index.html`) is copied into
   `app/src/main/assets/www/`; root-absolute `/assets/...` URLs are rewritten to
   `./assets/...`.
4. `./gradlew testDebugUnitTest assembleDebug` → APK.

The app serves content from `https://appassets.androidplatform.net/assets/www/`
via `WebViewAssetLoader`, so ES modules, `fetch`, `localStorage` and WebGL work
offline with no `file://` CORS errors. Hardware acceleration is on and the back
button walks WebView history first.

### `android_apk` pipeline

1. Template copied to `/tmp/product_work/<project>`; `applicationId` becomes
   `com.artgen.<slug>`, `app_name` becomes a tidy label.
2. **Architect** writes `SPEC.md` (screens, state, layouts, testable logic,
   verify plan).
3. **Builder** implements Kotlin + XML + Material 3 with unit tests, keeping the
   Gradle/AGP/Kotlin/SDK versions and `com.artgen.app` namespace pinned.
4. **Verify** runs `testDebugUnitTest assembleDebug`; on failure the exact log
   goes back to the builder, max 2 repairs.

Focus Timer reference run: 13/13 unit tests pass; `aapt2` confirmed the exported
launcher, `hardwareAccelerated=true`, minSdk 24 / targetSdk 34.

### Validation gate (`_shared/android_build.sh`)

APK must exist, be > 500 KB, pass `unzip -t`, contain `AndroidManifest.xml`,
and — for `web_to_apk` — contain `assets/www/index.html`; `aapt2 dump badging`
output is logged when available. Only then `STATUS=VERIFIED` and the upload step
pushes it to `apks/`.

### From Calendar / Tasks

| Tag | Result |
|---|---|
| `[BUILD] [TYPE:web_to_apk] [NAME:solar-3d-lab-apk] solar-3d-lab` | APK of an existing project |
| `[BUILD] [TYPE:android_apk] [NAME:focus-timer-apk] <brief>` | native Kotlin app |

### Android troubleshooting

| Symptom | Fix |
|---|---|
| `SDK location not found` | workflow exports `ANDROID_HOME`; don't set `local.properties` |
| `platforms;android-34 missing` | `sdkmanager` installs it; check the step log |
| `Unsupported class file major version` | JDK must be 17 (temurin) |
| `Unresolved reference: R` | layout must live in `res/layout/`, package `com.artgen.app` |
| Gradle download slow | first run only; `~/.gradle` is cached afterwards |
| APK < 500 KB | debug APK without resources — check the build actually ran |
| `android-emulator.yml`: `adb: device 'emulator-5554' not found` | runner has no nested KVM (`-accel off`); workflow is manual/experimental — do not retry, do not add push triggers |

---

## 12. Incremental upgrade (same project name)

Ek hi naam se dobara build karo to pipeline pehle purana release restore karta hai, phir sirf delta lagata hai:

```
build16 "solar-3d-lab" web_3d "<new features only>"
```

| Step | Behaviour |
|---|---|
| Restore | `_shared/callback.sh list_assets web_builds "<project>.tar.gz"` → `download_chunked` → `/tmp/prev_app.tar.gz` → safe extract (symlinks/`..` reject) into `WORK_DIR`. Log line: `INCREMENTAL_RESTORE=OK project=<name>` |
| No archive | Normal first build; log says `INCREMENTAL_RESTORE=NONE` |
| Architect | `UPDATE_PLAN.md` — (a) what must stay, (b) smallest additions, (c) files touched, (d) QA gate |
| Builder | Only the delta; identity/design/working features preserved |
| Memory | `_shared/context_md.py` writes `CONTEXT.md` (stack, entrypoints, `artgen.run.json`, last QA gate, changelog) before packing |
| Android | `android_apk` also restores (when the archive really is a Gradle app) and packs clean source (`no .gradle/ build/ .git`) to `web_builds/<project>.tar.gz` |

Docs MCP: `/tmp/oc_builder_cfg.json` (`@upstash/context7-mcp`) loads for Architect + Builder only. QA/repair always run without MCP, so verification never depends on an external service.

### Failure codes (`/tmp/artgen_diag.json`)

Every agent call goes through `_shared/retry_agent.sh`, which retries only transient failures (3 attempts, 5s -> 12s) and switches to the fallback model on 429/502/503/timeout. `_shared/diag.py` writes the outcome and TASK_RESULT appends `[CODE=...]` on failure:

| Code | Meaning |
|---|---|
| `ERR_RATE_LIMIT` | provider 429 / RESOURCE_EXHAUSTED after all attempts |
| `ERR_AUTH` | 401/403, bad API key, permission denied |
| `ERR_DEPS` | npm/pip install failure |
| `ERR_BUILD` | tsc / Gradle `assembleDebug` / render failure |
| `ERR_QA` | Playwright gate never passed |
| `ERR_GPU_QUOTA` | no GPU / CUDA / T4 quota |
| `ERR_TIMEOUT` | stage hit its timeout (exit 124) |
| `ERR_DRIVE` | Drive upload/download/listing failed |
| `ERR_UNKNOWN` | anything unclassified — read the sanitized `detail` |

Inspect with `python3 _shared/diag.py show`; the detail is always < 200 chars and has URLs/tokens redacted.

Troubleshooting:

| Symptom | Fix |
|---|---|
| `INCREMENTAL_RESTORE=NONE (APPS_SCRIPT_URL/TOKEN not set)` | the agent step must export both secrets (already in `product-build.yml`) |
| `FAILED_EXTRACT` | archive has absolute paths/links — it is rejected on purpose |
| `DISCARD (not a Gradle app)` | archive was a web project; template wins, build still proceeds |
| Two `web_builds/<project>.tar.gz` | delete the older duplicate: `trash_asset` by `file_id` |
| Context7 timeout / rate limit | ignore — prompts tell the agent to continue offline |

---

_Last updated: 2026-12-10 (phase 4: incremental memory) · owner: ARTGEN factory · yeh doc `docs/INDEX.md` se linked hai._
