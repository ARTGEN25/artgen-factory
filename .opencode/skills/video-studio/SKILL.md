---
name: Video Studio
description: Author the narration and storyboard for a short video (reel/short) that a deterministic render pipeline turns into a finished MP4. Use for any "make a video / short / reel about X" task.
---

# Video Studio

You are the **writer and storyboard artist**, not the renderer. You author
exactly two files inside `/tmp/video_work`:

1. `script.txt` — the narration, plain text, one idea per line.
2. `public/storyboard.json` — title, hook, CTA, palette, and 3-5 scenes.

A separate, deterministic build step owns voice generation, word timestamps,
ZeroGPU artwork, the optional Kaggle T4 Blender shot, Remotion HUD cards, the
fast FFmpeg master (2.5D motion + karaoke captions), verification and Drive
upload. Your job ends when those two files are valid.

## Hard boundaries

- **Do not edit** `.tsx`, `src/`, `package.json`, `tsconfig.json`,
  `remotion.config.ts`, or anything under `public/` except `storyboard.json`.
- **Do not run** `npx remotion render`, `remotion still`, `ffmpeg`, `npx tsc`,
  `video_audio.py`, `hf_visuals.py`, `kaggle_visuals.py` or `kaggle_3d.py`. The
  build step runs them with the right flags, quota and parallelism.
- **Do not** create a second composition, delete `voice.mp3`/`words.json`, or
  print tokens, keys, or upload URLs.
- Read-only inspection is fine: `ls public/assets`, `cat public/assets/...`
  metadata, `pwd`.

## script.txt

- Roughly **2.4 words per second**: a 6 s short is 14-16 words, a 12 s short
  is about 28-30 words, a 20 s short about 45.
- One claim per line. Concrete numbers, verbs, contrast.
- No filler ("in today's fast-paced world", "revolutionary", "game-changing").
- Open with a tension or promise in the first 6-10 words.
- End with one crisp takeaway or CTA.
- Plain ASCII where possible; no stage directions, emoji, or markdown.

Example:

```text
A single teaspoon of neutron star weighs six billion tons.
That is heavier than Mount Everest.
The universe packs a mountain into a sugar cube.
```

## public/storyboard.json

Exact schema (all text fields are strings; `palette` is 4 hex colours):

```json
{
  "title": "Six Billion Tons",
  "hook": "A teaspoon heavier than Everest.",
  "cta": "Follow for more scale-breaking facts.",
  "palette": ["#070b12", "#12203c", "#22d3ee", "#a78bfa"],
  "scenes": [
    {"kicker": "01", "text": "One teaspoon weighs six billion tons.",
     "layout": "stat_counter", "stat_value": 6000000000, "stat_unit": "tons",
     "stat_label": "in a single teaspoon", "subtext": "Neutron-star matter is absurdly dense.",
     "visual": "scale_balance", "icon": "atom",
     "character": {"enabled": true, "mood": "shocked"}},
    {"kicker": "02", "text": "A mountain inside a sugar cube.", "layout": "callout",
     "badge": "THE SCALE", "bullets": ["One teaspoon", "Six billion tons", "One mountain"],
     "icon": "sparkles", "character": {"enabled": true, "mood": "explaining"}},
    {"kicker": "03", "text": "How a teaspoon compares to Everest.",
     "layout": "versus_split", "left_label": "Teaspoon", "left_value": "Sugar cube",
     "right_label": "Everest", "right_value": "Mountain", "vs_badge": "VS",
     "visual": "earth_globe", "icon": "globe",
     "character": {"enabled": true, "mood": "celebrating"}}
  ]
}
```

### Scene layouts

`text` is always required: it drives narration and captions. `layout` then
decides how that scene is drawn on screen. Mix **at least two different
layouts** per storyboard; do not ship four identical cards.

| layout | reads best for | optional fields |
| --- | --- | --- |
| `card` (default) | one bold line | `text`, `highlight` |
| `stat_counter` | one hero number that counts up | `stat_value` (number), `stat_unit`, `stat_label`, `subtext` |
| `versus_split` | two things compared | `left_label`, `left_value`, `right_label`, `right_value`, `vs_badge` |
| `bar_chart` | 2-4 ranked sizes | `bars`: `[{"label": "...", "value": 123, "highlight": true}]` |
| `callout` | a takeaway with a short list | `badge`, `bullets`: up to 3 strings |

- `stat_value` and every `bars[].value` must be plain finite numbers, never
  strings with units. Put the unit in `stat_unit` / `bars[].label`.
- `bar_chart` needs 2-4 bars with values greater than zero.
- Keep layout text short: `stat_label` is one line, `bullets` are 2-6 words.
- Only numbers already given by the topic; never invent a measurement.

### Motion graphics: `visual`, `icon`, `character`

Every scene may also carry three optional fields that make the reel look
produced instead of like a slideshow.

| field | meaning | values |
| --- | --- | --- |
| `visual` | one large animated SVG object drawn above the text | `solar_planets`, `earth_globe`, `rocket`, `brain_ai`, `scale_balance`, `trophy`, `cpu_chip`, `clock_time` |
| `icon` | small Lucide icon badge on the scene | `rocket`, `star`, `brain`, `cpu`, `globe`, `zap`, `flame`, `trophy`, `clock`, `sparkles`, `trending`, `shield`, `atom`, `layers` |
| `character` | corner explainer bot, lip-synced to the narration | `{"enabled": true, "mood": "shocked" \| "explaining" \| "celebrating" \| "thinking"}` |

- Use 1-2 `visual`s per reel, on the scenes where a picture beats a number
  (e.g. `solar_planets` for a space comparison, `rocket` for launches,
  `brain_ai` for AI, `cpu_chip` for hardware).
- Add `icon` to most scenes; it is cheap and makes captions feel designed.
- Turn `character` on for the hook and the takeaway at least. Match the mood to
  the line: `shocked` on the twist, `thinking` mid-explanation, `celebrating`
  on the payoff.
- Unknown keys are ignored safely, so never use a made-up `visual` name.

Rules:

- **Replace the boilerplate.** The work dir ships a generic
  `public/storyboard.json` ("Cloud coding wins"). Overwrite it completely with
  the topic's story; do not leave any of its scenes in place.
- **3-5 scenes**, each one idea, 4-12 words of `text`.
- `highlight` entries must be exact substrings of that scene's `text`
  (case-insensitive), 1-2 words, at most 3 per scene.
- `kicker` is a short label (for example `01`, `THE SCALE`, `WHY`).
- `title` is 2-5 words; `hook` is the single most arresting line.
- `palette` is `[background, deep, accent, accent2]`: dark neutral base, one
  saturated accent, one partner used sparingly. Avoid all-purple gradients.
- Keep the total narration close to the requested duration. Do not invent
  facts; if the topic gives numbers, use them exactly.

### AI 3D visuals: `visual_prompt`, `hero`, `blender_3d`, `hud`

These four optional fields upgrade the reel from motion graphics to real 3D art.

| field | meaning | values |
| --- | --- | --- |
| `visual_prompt` | shot description for a ZeroGPU 3D still (FLUX) | 10-30 words, visible subject + camera + light |
| `hero` | also try a 3-5 s image-to-video clip of this scene | `true` on 1-2 scenes max |
| `blender_3d` | one optional Kaggle T4 Blender Cycles shot | `true`, or a theme: `solar_planets` / `neutron_star` / `3d_orbit` / `3d_stat_towers` |
| `hud` | override the compact glass HUD card | `{"badge": "...", "title": "...", "stat": 6000000000, "unit": "tons", "icon": "atom"}` |

- `visual_prompt` must describe what the viewer sees, in 3D Pixar / cinematic
  terms, and must never contain text, letters, watermarks or captions.
  Good: `"a shocked 3D Pixar astronaut holding a glowing teaspoon of starlight,
  planet-sized neutron star behind him, rim light, shallow depth of field"`.
- Put `visual_prompt` on 2-3 scenes: the hook, the scale shot, and the payoff.
- `hero: true` costs extra GPU seconds; use it on one scene, two at most.
- `blender_3d` is a bonus render that can be skipped by the T4 queue; the scene
  still looks good without it, so never depend on it for meaning.
- `hud` is a small pill in the upper third (badge + title + optional big stat).
  Keep `title` under 8 words; it is a card, not a paragraph.

**Automatic routing (no extra fields needed).** The build validates every still
with `visual_check.py` (a black, white or corrupt file is deleted). If fewer
than two valid stills arrive, or `blender_3d` is set, one Kaggle T4 kernel fills
the gaps with SDXL-Turbo in the same GPU slot as the Blender shot. If both GPU
routes fail, a procedural animated starfield carries the reel - never a flat
dark frame. You only need to describe good shots; the router decides where they
are rendered.

### Stock B-roll (optional)

Add `"broll_query": "earth from space"` (2-5 words) to a scene when real
footage would carry the claim better than motion graphics. The build may fetch
a free clip from Pexels/Pixabay, validate it, and wire it automatically. If no
stock key is configured or the fetch is skipped, the rich layout still renders,
so never rely on B-roll for meaning.

### Real footage (optional)

Only when the task ships a raw folder, files are pre-downloaded to
`public/assets/`. Reference a file that actually exists:

```json
{"kicker": "02", "text": "Heavier than Mount Everest.",
 "highlight": ["Mount Everest"],
 "media": {"type": "image", "src": "assets/everest.jpg"}}
```

- `type` is `image` or `video`; `src` is relative to `public/`.
- Use `ls public/assets` first. Never reference a missing file.
- Prefer motion graphics for abstract claims; use footage only where it
  carries the point.

## Design choices you still own

The template renders a dark editorial look with grain, vignette and
word-synced captions. Make the storyboard feel intentional:

- **Hook first.** The `hook` must land in under a second.
- **Build.** Each scene adds information; never repeat the previous claim.
- **Numbers read as scale.** Put the number in `text` and highlight it.
- **Outro.** The last scene is the takeaway, not a new fact.
- **Palette discipline.** One accent colour; let neutrals do the rest.

## Finish

Before you stop, confirm both files exist and the JSON parses:

```sh
test -s script.txt && echo SCRIPT_OK
python3 - <<'PY'
import json
s = json.load(open("public/storyboard.json"))
assert isinstance(s.get("scenes"), list) and 3 <= len(s["scenes"]) <= 5
print("STORYBOARD_OK scenes=%d" % len(s["scenes"]))
PY
```

Then stop. The build step narrates, renders, verifies and uploads the MP4.

## Reference files (planning — asset sourcing not yet built)

- `context/02_VIDEO_ASSET_SOURCING_CONTEXT.md` — decision order: cache → credit ledger → free web AI via Browser Agent → stock → procedural.
- `system_prompts/02_VIDEO_ASSET_SOURCING_SYSTEM_PROMPT.md` — sourcing sub-agent role.
- Credit ledger schema shared with the browser side: `../browser-agent/context/06_CREDIT_LEDGER_SCHEMA_CONTEXT.md`.
- **Status:** these describe the planned Phase 6/7 sourcing path. The live pipeline still routes visuals as HF ZeroGPU → Kaggle T4 → procedural (with optional stock `broll_query`); nothing here changes the hard boundaries above.
