#!/usr/bin/env python3
"""_shared/video_assemble.py - fast FFmpeg master for VIDEO_STUDIO.

Two modes, both driven by public/storyboard.json + public/voice.mp3:

  hud-specs   -> writes /tmp/hud_spec_<n>.json + /tmp/hud_map.json so the caller
                 can render at most three transparent Remotion HudCard stills.
  assemble    -> per-scene segments (Drive asset / kaggle_3d / HF I2V / HF PNG
                 2.5D zoompan / palette gradient), 0.25 s xfade stitch, HUD
                 overlay, burned .ass karaoke captions, muxed narration.

Priority per scene: Drive media -> kaggle_3d.mp4 (3D scene) -> hf_scene_<i>.mp4
-> hf_scene_<i>.png -> palette gradient.
"""

import json
import math
import os
import subprocess
import sys

FPS = 30
XFADE = 0.25
# Step 6: fast low-res draft preview (storyboard approval gate) before the
# heavy 1080x1920 final render. Same timeline/captions, ~5x fewer pixels.
PREVIEW_FPS = 24
PREVIEW_PRESET = "ultrafast"
PREVIEW_CRF = 30
PREVIEW_DIMS = {"9:16": (480, 854), "16:9": (640, 360)}


def ffprobe_duration(path):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", path],
            capture_output=True, text=True, timeout=60,
        )
        return float(out.stdout.strip())
    except Exception:
        return 0.0


def load_story():
    with open("public/storyboard.json", "r", encoding="utf-8") as fh:
        return json.load(fh)


def dims(fmt, preview=False):
    if preview:
        return PREVIEW_DIMS.get(str(fmt or "9:16"), PREVIEW_DIMS["9:16"])
    return (1080, 1920) if fmt != "16:9" else (1920, 1080)


def preview_dims(fmt):
    return dims(fmt, preview=True)


def accents(story):
    pal = [str(c) for c in (story.get("palette") or [])]
    accent = pal[2] if len(pal) > 2 else "#22d3ee"
    accent2 = pal[3] if len(pal) > 3 else "#a78bfa"
    base0 = (pal[0] if pal else "#070b12").lstrip("#")
    base1 = (pal[1] if len(pal) > 1 else "#12203c").lstrip("#")
    return accent, accent2, base0, base1


# ---------------------------------------------------------------------------
# Mode 1: HUD card specs
# ---------------------------------------------------------------------------
def hud_specs():
    story = load_story()
    accent, accent2, _c0, _c1 = accents(story)
    w, h = dims(os.environ.get("FORMAT_IN", "9:16"))

    specs = []
    seen = {}
    mapping = {}
    for index, scene in enumerate(story.get("scenes") or []):
        hud = scene.get("hud") if isinstance(scene.get("hud"), dict) else {}
        props = {
            "badge": str(hud.get("badge") or scene.get("kicker") or "")[:22],
            "title": str(hud.get("title") or scene.get("text") or "")[:46],
            "icon": str(hud.get("icon") or scene.get("icon") or "sparkles"),
            "accent": accent,
            "accent2": accent2,
            "width": w,
            "height": h,
        }
        stat = hud.get("stat", scene.get("stat_value"))
        if stat is not None:
            props["statValue"] = stat
        unit = str(hud.get("unit") or scene.get("stat_unit") or "")[:14]
        if unit:
            props["statUnit"] = unit
        if not props["title"] and not props["badge"]:
            continue

        key = json.dumps(props, sort_keys=True)
        if key not in seen:
            if len(specs) >= 3:
                seen[key] = 0
            else:
                seen[key] = len(specs)
                specs.append(props)
        mapping[str(index)] = seen[key]

    for i, props in enumerate(specs):
        with open("/tmp/hud_spec_%d.json" % i, "w", encoding="utf-8") as fh:
            json.dump(props, fh)
    with open("/tmp/hud_map.json", "w", encoding="utf-8") as fh:
        json.dump(mapping, fh)
    print(len(specs))
    return 0


# ---------------------------------------------------------------------------
# Mode 2: assembly
# ---------------------------------------------------------------------------
def pick_sources(scenes):
    blender_index = None
    for index, scene in enumerate(scenes):
        if scene.get("blender_3d"):
            blender_index = index
            break
    if blender_index is None:
        for index, scene in enumerate(scenes):
            blob = " ".join(str(scene.get(k) or "") for k in
                            ("visual_prompt", "visual", "text", "kicker")).lower()
            if any(t in blob for t in ("solar", "planet", "orbit", "neutron",
                                       "star", "galaxy", "space")):
                blender_index = index
                break

    has_3d = os.path.isfile("public/assets/kaggle_3d.mp4")
    sources = []
    for index, scene in enumerate(scenes):
        media = scene.get("media") or {}
        src = str(media.get("src") or "").lstrip("/")
        if src and os.path.isfile(os.path.join("public", src)):
            kind = "video" if media.get("type") == "video" else "image"
            sources.append((kind, os.path.join("public", src), "drive"))
            continue
        if index == blender_index and has_3d:
            sources.append(("video", "public/assets/kaggle_3d.mp4", "kaggle_3d"))
            continue
        mp4 = "public/assets/hf_scene_%d.mp4" % index
        if os.path.isfile(mp4):
            sources.append(("video", mp4, "hf_i2v"))
            continue
        png = "public/assets/hf_scene_%d.png" % index
        if os.path.isfile(png):
            sources.append(("image", png, "hf_flux"))
            continue
        # No AI asset for this scene. Prefer the animated procedural clip over
        # the flat gradient so a quota-out reel still moves.
        if os.path.isfile("public/assets/proc_fallback.mp4"):
            sources.append(("video", "public/assets/proc_fallback.mp4", "procedural"))
        else:
            sources.append(("gradient", "", "gradient"))
    return sources


def build_segment(index, kind, src, duration, hud_png, w, h, c0, c1,
                  zoom_in=False, fps=FPS, preset="veryfast", crf=20):
    out = "out/seg/seg_%02d.mp4" % index
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]

    # The hook cut opens slightly tighter: a faster zoom reads as energy on a
    # phone screen without a hard whip-pan.
    zoom = "min(1.0+0.0024*on,1.20)" if zoom_in else "min(1.0+0.0010*on,1.12)"
    zoom_flt = (
        "zoompan=z='%s':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
        "d=1:s=%dx%d:fps=%d,setsar=1" % (zoom, w, h, fps)
    )

    if kind == "image":
        cmd += ["-loop", "1", "-i", src]
        base = (
            "scale=%d:%d:force_original_aspect_ratio=increase,crop=%d:%d,%s"
            % (w * 2, h * 2, w, h, zoom_flt)
        )
    elif kind == "video":
        cmd += ["-stream_loop", "-1", "-i", src]
        if zoom_in:
            base = (
                "scale=%d:%d:force_original_aspect_ratio=increase,crop=%d:%d,"
                "%s" % (w * 2, h * 2, w, h, zoom_flt)
            )
        else:
            base = (
                "scale=%d:%d:force_original_aspect_ratio=increase,crop=%d:%d,"
                "fps=%d,setsar=1" % (w, h, w, h, fps)
            )
    else:
        cmd += ["-f", "lavfi", "-i",
                "gradients=s=%dx%d:c0=0x%s:c1=0x%s:speed=0.02" % (w, h, c0, c1)]
        base = "format=yuv420p,setsar=1"

    has_hud = bool(hud_png) and os.path.isfile(hud_png)
    if has_hud:
        cmd += ["-loop", "1", "-i", hud_png]
        fade = max(0.18, min(0.45, duration / 4.0))
        fc = (
            "[0:v]%s[b];[1:v]format=rgba,fade=t=in:st=0:d=%.2f:alpha=1,"
            "fade=t=out:st=%.2f:d=%.2f:alpha=1[h];"
            "[b][h]overlay=0:0:format=auto,format=yuv420p[v]"
            % (base, fade, max(0.0, duration - fade), fade)
        )
    else:
        fc = "[0:v]%s,format=yuv420p[v]" % base

    cmd += ["-filter_complex", fc, "-map", "[v]", "-t", "%.3f" % duration,
            "-r", str(fps), "-c:v", "libx264", "-preset", preset,
            "-crf", str(crf), "-pix_fmt", "yuv420p", "-an", out]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode == 0 and os.path.isfile(out) and os.path.getsize(out) > 2048:
        return out

    tail = (result.stderr or "").strip().splitlines()[-2:]
    print("SEG_FAIL %d kind=%s %s" % (index, kind, " | ".join(tail))[:300])

    # Last resort: palette gradient with the HUD still on top.
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
           "-f", "lavfi", "-i", "gradients=s=%dx%d:c0=0x%s:c1=0x%s:speed=0.02"
           % (w, h, c0, c1)]
    if has_hud:
        cmd += ["-loop", "1", "-i", hud_png]
        fc = ("[0:v]format=yuv420p[b];[1:v]format=rgba[h];"
              "[b][h]overlay=0:0:format=auto,format=yuv420p[v]")
    else:
        fc = "[0:v]format=yuv420p[v]"
    cmd += ["-filter_complex", fc, "-map", "[v]", "-t", "%.3f" % duration,
            "-r", str(fps), "-c:v", "libx264", "-preset", preset,
            "-crf", str(crf), "-pix_fmt", "yuv420p", "-an", out]
    subprocess.run(cmd, capture_output=True, text=True)
    return out


def ass_color(hex_color):
    value = str(hex_color or "").lstrip("#")
    if len(value) != 6:
        value = "22d3ee"
    r, g, b = value[0:2], value[2:4], value[4:6]
    return "&H00%s%s%s" % (b.upper(), g.upper(), r.upper())


def ass_time(ms):
    ms = max(0, int(ms))
    hours, ms = divmod(ms, 3600000)
    minutes, ms = divmod(ms, 60000)
    seconds, ms = divmod(ms, 1000)
    return "%d:%02d:%02d.%02d" % (hours, minutes, seconds, int(ms / 10))


def write_ass(words, accent, fmt, total_ms, preview=False):
    accent_hex = ass_color(accent)
    white = "&H00FFFFFF"
    base_w, base_h = dims(fmt)
    play_w, play_h = dims(fmt, preview=preview)
    scale = float(play_h) / float(base_h)
    font_size = max(12, int(round((66 if fmt != "16:9" else 54) * scale)))
    margin_v = max(12, int(round((420 if fmt != "16:9" else 96) * scale)))

    # Group words into 1-4 word caption lines.
    lines = []
    current = []
    for word in words:
        text = str(word.get("word") or "").strip()
        if not text:
            continue
        if current:
            gap = int(word.get("startMs", 0)) - int(current[-1].get("endMs", 0))
            joined = " ".join(str(w["word"]) for w in current) + " " + text
            if len(current) >= 4 or len(joined) > 22 or gap > 900:
                lines.append(current)
                current = []
        current.append(word)
    if current:
        lines.append(current)

    events = 0
    rows = []
    for line in lines:
        for j, word in enumerate(line):
            start = int(word.get("startMs", 0))
            if j + 1 < len(line):
                end = int(line[j + 1].get("startMs", start + 400))
            else:
                end = min(int(word.get("endMs", start + 500)) + 220, total_ms)
            end = max(start + 120, end)
            parts = []
            for k, other in enumerate(line):
                token = str(other.get("word") or "").replace("{", "(").replace("}", ")")
                if k == j:
                    parts.append("{\\c%s\\fscx108\\fscy108}%s{\\c%s\\fscx100\\fscy100}"
                                 % (accent_hex, token, white))
                else:
                    parts.append(token)
            rows.append("Dialogue: 0,%s,%s,K,,0,0,0,,{\\blur2}%s"
                        % (ass_time(start), ass_time(end), " ".join(parts)))
            events += 1

    body = "\n".join(rows)
    content = """[Script Info]
ScriptType: v4.00+
PlayResX: %d
PlayResY: %d
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: K,DejaVu Sans,%d,%s,%s,%s,&H96000000,-1,0,0,0,100,100,1.5,0,1,4,2,2,80,80,%d,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
%s
""" % (play_w, play_h, font_size, white, white, accent_hex, margin_v, body)

    with open("captions.ass", "w", encoding="utf-8") as fh:
        fh.write(content)
    print("ASS_KARAOKE_CAPTIONS=events=%d lines=%d" % (events, len(lines)))
    return events


def assemble(preview=False, out_path=None):
    story = load_story()
    scenes = story.get("scenes") or []
    fmt = os.environ.get("FORMAT_IN", "9:16")
    w, h = dims(fmt, preview=preview)
    fps = PREVIEW_FPS if preview else FPS
    preset = PREVIEW_PRESET if preview else "veryfast"
    crf = PREVIEW_CRF if preview else 20
    output = out_path or ("out/preview.mp4" if preview else "out/final.mp4")
    accent, _accent2, c0, c1 = accents(story)

    total = ffprobe_duration("public/voice.mp3")
    if total <= 1.0:
        print("ASSEMBLE_FAIL: voice.mp3 missing or too short", file=sys.stderr)
        return 1
    duration = round(total - 0.05, 3)

    try:
        words = json.load(open("public/words.json", "r", encoding="utf-8"))
    except Exception:
        words = []

    n = len(scenes)
    weights = [max(1, len(str(s.get("text") or "").split())) for s in scenes]
    weight_sum = sum(weights) or 1
    lengths = [round((duration + XFADE * (n - 1)) * wt / weight_sum, 3) for wt in weights]

    # Creator pacing: the first cut lands at or before 2.5s. The time it gives
    # up is redistributed to the rest so the audio and video stay in sync.
    if n >= 2 and lengths[0] > 2.5:
        hook = 2.5
        moved = lengths[0] - hook
        lengths[0] = hook
        rest_weight = float(sum(weights[1:])) or 1.0
        for i in range(1, n):
            lengths[i] = round(lengths[i] + moved * weights[i] / rest_weight, 3)
        target = round(duration + XFADE * (n - 1), 3)
        lengths[-1] = round(target - sum(lengths[:-1]), 3)
        print("HOOK_PACING first=%.2fs total=%.2fs" % (lengths[0], sum(lengths)))

    try:
        hud_map = json.load(open("/tmp/hud_map.json", "r", encoding="utf-8"))
    except Exception:
        hud_map = {}

    sources = pick_sources(scenes)
    os.makedirs("out/seg", exist_ok=True)

    for index, ((kind, src, origin), length) in enumerate(zip(sources, lengths)):
        hud_png = "out/hud/hud_%s.png" % hud_map.get(str(index), 0)
        build_segment(index, kind, src, length, hud_png, w, h, c0, c1,
                      zoom_in=(index == 0), fps=fps, preset=preset, crf=crf)
        print("SCENE_SRC=%d %s %s %.2fs" % (index, origin, os.path.basename(src) or "-", length))

    write_ass(words, accent, fmt, int(total * 1000), preview=preview)

    inputs = []
    for index in range(n):
        inputs += ["-i", "out/seg/seg_%02d.mp4" % index]
    inputs += ["-i", "public/voice.mp3"]

    parts = []
    prev = "[0:v]"
    offset = 0.0
    for k in range(1, n):
        offset += lengths[k - 1] - XFADE
        parts.append("%s[%d:v]xfade=transition=fade:duration=%.3f:offset=%.3f[x%d]"
                     % (prev, k, XFADE, max(0.0, offset), k))
        prev = "[x%d]" % k
    parts.append("%sass=captions.ass[vout]" % prev)
    graph = ";".join(parts)

    parent = os.path.dirname(output)
    if parent:
        os.makedirs(parent, exist_ok=True)
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"] + inputs + [
        "-filter_complex", graph, "-map", "[vout]", "-map", "%d:a" % n,
        "-c:v", "libx264", "-preset", preset, "-crf", str(crf),
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        "-movflags", "+faststart", "-t", "%.3f" % duration, output,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    ok = result.returncode == 0 and os.path.isfile(output)
    if not ok:
        print("XFADE_FAIL %s" % " | ".join((result.stderr or "").strip().splitlines()[-2:])[:300])
        # Plain concat fallback: no transitions, same captions/audio.
        with open("/tmp/segs.txt", "w", encoding="utf-8") as fh:
            for index in range(n):
                fh.write("file '%s'\n" % os.path.abspath("out/seg/seg_%02d.mp4" % index))
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
               "-f", "concat", "-safe", "0", "-i", "/tmp/segs.txt",
               "-i", "public/voice.mp3",
               "-vf", "ass=captions.ass", "-map", "0:v", "-map", "1:a",
               "-c:v", "libx264", "-preset", preset, "-crf", str(crf),
               "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
               "-ar", "48000", "-movflags", "+faststart",
               "-t", "%.3f" % duration, output]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            print("ASSEMBLE_FAIL %s" % " | ".join((result.stderr or "").strip().splitlines()[-2:])[:300],
                  file=sys.stderr)
            return 1

    print("ASSEMBLE_OK mode=%s duration=%.2fs scenes=%d out=%s"
          % ("preview" if preview else "final", duration, n, output))
    return 0


def _parse_cli(argv):
    args = list(argv or [])
    mode = ""
    if args and not args[0].startswith("-"):
        mode = args.pop(0)
    preview = mode == "preview"
    out_path = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--preview":
            preview = True
        elif arg == "--preview-out":
            i += 1
            if i >= len(args):
                raise ValueError("--preview-out requires a path")
            out_path = args[i]
            preview = True
        elif arg.startswith("--preview-out="):
            out_path = arg.split("=", 1)[1]
            preview = True
        else:
            raise ValueError("unknown option: %s" % arg)
        i += 1
    if mode == "preview":
        mode = "assemble"
    return mode, preview, out_path


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        mode, preview, out_path = _parse_cli(args)
    except ValueError as exc:
        print("video_assemble.py: %s" % exc, file=sys.stderr)
        return 2
    if mode == "hud-specs":
        return hud_specs()
    if mode == "assemble" or (mode == "" and preview):
        return assemble(preview=preview, out_path=out_path)
    print("usage: video_assemble.py hud-specs|assemble [--preview] [--preview-out PATH]",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
