# ARTGEN Factory — State

- **Status:** READY — Phase 1 product pipeline: 3-stage senior agent (architect → builder → QA/repair) with a real Playwright WebGL gate.
- **Last completed:** Phase 1 `PRODUCT_BUILD` — four focused skills (`frontend-3d-design`, `fullstack-backend`, `bots-automation`, `qa-verifier`), `_shared/qa_verify.py` (desktop 1280x800 + mobile 390x844, console/pageerror/text/WebGL canvas), `_shared/senior_agent.sh` (SPEC.md → build → install/build/serve/verify with up to 2 repair loops, clean `/tmp/<project>.tar.gz`), `.github/workflows/product-build.yml` (30 min, Node 22 + Playwright cache, archive → `web_builds`, QA → `qa_reports`, `REGISTER_PROJECT` → `Projects_Index`, `TASK_RESULT`), gateway `PRODUCT_BUILD` + `build16`.
- **Workflows:** `runner.yml` (heavy exec), `browser-live.yml`, `dev-bridge.yml`, `video-studio.yml`, `product-build.yml`, `_shared-smoke.yml`
- **Proven run:** `build16 solar-3d-lab web_3d "..."` -> run 48483663044 `success` in 18m28s of a 30m cap (architect 58s, SPEC.md 5.2KB; builder hit the 15m stage cap but the tree was complete; static gate -> `npm run dev` on 127.0.0.1:3000 -> Playwright desktop+mobile passed on attempt 1, 0 repairs needed); `web_builds/solar-3d-lab.tar.gz` (3.6MB, 29 entries, no node_modules/dist) + 3 `qa_reports` artifacts; Projects_Index row VERIFIED with Drive link. Note: a repair loop is only reachable by raising
  the job cap past 30m or lowering `STAGE_TIMEOUT`.
- **Next step:** run `build16 <project> <web_3d|fullstack|bot> "<prompt>"` for the next product; extend the QA gate with visual diffing once two consecutive builds pass.
- **Last updated:** 2026-12-10
