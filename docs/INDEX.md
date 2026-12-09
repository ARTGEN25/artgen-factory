# Docs Index

Read this file first, then open only the matching file.

- `../STATE.md` — current state, last completed task, next step.
- `specs/README.md` — spec template and usage.
- `memory/planner.md` — planning rules: specs, prompt limit, HOLD/[AUTO], tests.
- `memory/builder.md` — build rules: @v7 actions, git identity, redirects, model quota, STATE updates.
- `../apps/sys_digest/digest.py` — JSON system status → clean Markdown/text digest; CLI via stdin or file. Tests: `test_digest.py` (2 pytest tests).
- `../apps/hello_artgent/main.py` — `get_greeting()` (default "Hello Artgent") + `--name` argparse CLI. Tests: `test_main.py` (9 pytest tests).
- `../apps/stream-ui/` — standalone Chrome CDP stream UI: `server.py` (aiohttp, binary JPEG over WebSocket), `stream.js` (single `STREAM_URL` plug-in point), `index.html`; protocol and local-run steps in `README.md`.
- `../_shared/callback.sh` — brain POST + Drive upload/download; `list_assets` and `download_chunked` page any-size assets in ≤2MB slices (size-verified).
- `../_shared/disk_clean.sh` — frees runner disk only when less than 40GB is available; otherwise prints the skip line and exits.
- `../_shared/video_audio.py` — narration → `voice.mp3` + `words.json`; optional `--bgm` mixes a ducked music bed, voice-only fallback.
- `../_shared/video_template/src/MainVideo.tsx` — Remotion composition; scenes accept `media: {type, src}` for real footage/stills behind the text.
- `../.opencode/skills/video-studio/SKILL.md` — editor rules: script, voice, storyboard, real footage, render and QA.
- `../.github/workflows/video-studio.yml` — topic → narrated MP4; prefetches `video_assets/<raw_folder>` into `public/assets/` before the agent runs.
