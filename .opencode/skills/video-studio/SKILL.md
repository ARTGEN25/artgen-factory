---
name: Video Studio
description: Produce a finished vertical/horizontal MP4 with narration, word-synced captions and motion graphics using the pre-wired Remotion 4 project in the current directory. Use for any "make a video / short / reel about X" task.
---

# Video Studio

You are in a **ready-to-render Remotion 4 project**. Dependencies are already
installed. Your job: write the script/storyboard, generate the voice track with
word timestamps, render, and hand back a valid MP4.

## Hard rules

- Never run `npm install`, `npm ci`, `npm update`, or edit `package.json`.
- Never edit `remotion.config.ts` or `tsconfig.json`.
- Never delete or rewrite `public/voice.mp3` or `public/words.json` by hand —
  only `video_audio.py` produces them.
- Never add a second entry point. The entry is `src/index.ts`, composition id is
  `MainVideo`.
- Keep `npx tsc --noEmit` at **0 errors**. Fix types instead of using `any`,
  `@ts-ignore`, or `as unknown as`.
- Never print tokens, API keys or upload URLs.

## Files

| File | Role |
| --- | --- |
| `video_audio.py` | narration text -> `public/voice.mp3` + `public/words.json` |
| `public/storyboard.json` | titles, hook, palette, 3-5 scenes (you write this) |
| `src/MainVideo.tsx` | the composition: background, hook, scenes, outro, audio |
| `src/CaptionTrack.tsx` | word-by-word karaoke captions from `words.json` |
| `src/Root.tsx` | registers `MainVideo` + `calculateMetadata` |

## Workflow

### 1. Script + storyboard

Match the narration to the requested length (roughly 2.4 words per second;
"6 seconds" ≈ 14-16 words). Write `script.txt`, then `public/storyboard.json`:

```json
{
  "title": "Why cloud coding wins",
  "hook": "Your laptop is the bottleneck.",
  "cta": "Build in the cloud.",
  "palette": ["#070b18", "#12203c", "#22d3ee", "#a78bfa"],
  "scenes": [
    {"kicker": "01", "text": "Boots in seconds, not minutes", "highlight": ["seconds"]},
    {"kicker": "02", "text": "16 GB runners do the heavy work", "highlight": ["16 GB"]},
    {"kicker": "03", "text": "Same repo, same tools, zero setup", "highlight": ["zero setup"]}
  ]
}
```

`palette` is `[background, deep, accent, accent2]`. `highlight` words are
rendered in the second accent colour — keep them short and exact substrings of
`text`.

### 2. Voice + timestamps

```sh
python3 video_audio.py --script script.txt --out-dir public --voice en-US-AndrewNeural
```

Use `--voice hi-IN-MadhurNeural` for Hindi narration. The command must print
`AUDIO_OK ... words=<n>`. If it fails, fix the script/network — do not fake
`words.json`.

### 3. Customise (only if the storyboard is not enough)

Edit `src/MainVideo.tsx` only when the topic needs a different look. Keep the
existing structure: `AbsoluteFill` background -> hook card -> scene blocks ->
outro -> `CaptionTrack` -> `Audio`. Then:

```sh
npx tsc --noEmit
```

### 4. Render

```sh
mkdir -p out
npx remotion render src/index.ts MainVideo out/raw.mp4 --concurrency=3 \
  ${CHROME_BIN:+--browser-executable="$CHROME_BIN"}
```

`CHROME_BIN` is already exported when a system Chrome exists — keep that flag,
it avoids a browser download. Duration comes from `calculateMetadata`, so do not
pass `--frames` unless you deliberately want a trim.

### 5. Polish

```sh
ffmpeg -y -i out/raw.mp4 -af loudnorm=I=-14:TP=-1.5:LRA=11 -c:v copy out/final.mp4
ffprobe -v error -show_entries format=duration,size -show_entries stream=codec_type,codec_name,width,height \
  -of default=nw=1 out/final.mp4
```

`final.mp4` must have exactly one video stream and one audio stream, and the
duration must be within ~0.3s of `voice.mp3`.

## Remotion 4 rules you must follow

1. **Animate from frames, never from CSS.** `transition`, `animation` and CSS
   keyframes do not exist in a render. Use `useCurrentFrame()` + `interpolate()`
   + `spring()`.
2. **Always clamp** interpolation:
   `interpolate(frame, [0, 30], [0, 1], {extrapolateLeft: 'clamp', extrapolateRight: 'clamp'})`.
3. **Springs** start at frame 0 of their own `Sequence`/offset:
   `spring({frame: frame - startFrame, fps, config: {damping: 16, mass: 0.7}})`.
4. **Assets** come from `public/` through `staticFile('voice.mp3')` — never a
   relative path, never an absolute path.
5. **Determinism**: no `Math.random()`, no `Date.now()`. Use `random(seed)` from
   `remotion` if you need noise.
6. **`delayRender` must always be paired** with `continueRender(handle)` — even
   on the error path — or the render hangs forever.
7. **Duration** is owned by `calculateMetadata` (audio length). Do not hardcode
   `durationInFrames` in the composition.
8. **Layout** must respect the passed `format`: `9:16` = 1080x1920,
   `16:9` = 1920x1080. Size things from `width`/`height`, never from constants
   that only fit one ratio.
9. **Type safety**: props are `MainVideoProps`; keep exported types accurate and
   annotate component props explicitly.
10. **Concurrency**: keep `--concurrency=3`; higher values exhaust runner RAM.

## Failure handling

- `tsc` error: fix the TSX and re-run `npx tsc --noEmit`. Never silence errors.
- Render error mentioning the browser: re-run with the `CHROME_BIN` flag intact.
- Render error mentioning a missing file: regenerate `voice.mp3`/`words.json`
  with `video_audio.py`; verify `public/storyboard.json` is valid JSON.
- Two failed render attempts: stop, and report the exact error plus which files
  exist in `public/` and `out/`.

## Done

Report: output path (`out/final.mp4`), duration, resolution, word count, and one
line describing the visual style.
