# ARTGEN Factory — State

- **Status:** READY — v2 bridge: chunked Drive assets, media-aware video, real Calendar e2e
- **Last completed:** v2 Phase B — `disk_clean.sh` fast path when >=40GB free; Apps Script `list_subfolder` / `download_asset_chunk` / `trash_asset` (@30) with gateway GET proxy; `_shared/callback.sh list_assets|download_chunked` (2.4MB SHA-256 round trip, 2 pages); `video_audio.py --bgm` ducked music bed; scene `media` (`<OffthreadVideo>`/`<Img>` + Ken Burns) in the template + skill; `test_calendar_e2e` real event -> queue -> SESSION_READY -> TASK_RESULT with 0 leftovers.
- **Workflows:** `runner.yml` (heavy exec), `browser-live.yml`, `dev-bridge.yml`, `video-studio.yml`, `_shared-smoke.yml`
- **Next step:** Video Studio run with a real `video_assets/<folder>` (footage + BGM)
- **Last updated:** 2026-12-02
