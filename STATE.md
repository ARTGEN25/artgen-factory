# ARTGEN Factory — State

- **Status:** READY — Phase 2 zero-manual-pull Auto-Preview: `PREVIEW_APP` + `preview16`, `[BUILD]`/`[PREVIEW]` tags, `artgen.run.json`, optional `VAULT_PAT` mirror.
- **Last completed:** Phase 2 Auto-Preview — `_shared/preview_boot.sh` (honours `artgen.run.json`, otherwise auto-detects npm build -> static `dist/` -> python http.server, python, or plain static; 60s HTTP wait), `.github/workflows/preview-app.yml` (Drive `web_builds/<project>.tar.gz` via `download_chunked` with traversal rejection -> boot -> Cloudflare tunnel -> `SESSION_READY mode=PREVIEW_APP` -> watchdog/keepalive -> `SESSION_CLOSED` + `TASK_RESULT`), `artgen.run.json` synth + Vite `allowedHosts` in `senior_agent.sh` and the 3D skill, optional `artgen-private/<project>/` mirror when `VAULT_PAT` is set, gateway `PREVIEW_APP` route + `project_name` passthrough, brain `[BUILD]`/`[PREVIEW]` intake + scheduler routing + preview announce, `preview16` / `vaultsync`.
- **Workflows:** `runner.yml` (heavy exec), `browser-live.yml`, `dev-bridge.yml`, `video-studio.yml`, `product-build.yml`, `preview-app.yml`, `_shared-smoke.yml`
- **Next step:** `preview16 <project>` any time a `web_builds` archive exists; `[BUILD]`/`[PREVIEW]` tags now dispatch from Calendar/Tasks.
- **Last updated:** 2026-12-10
