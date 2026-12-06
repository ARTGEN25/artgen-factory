#!/usr/bin/env bash
# _shared/video_build.sh — deterministic VIDEO_STUDIO render pipeline.
#
# OpenCode's only job is to author two files inside the work dir:
#   script.txt              narration text
#   public/storyboard.json  title/hook/cta/palette/scenes
#
# This script then owns the rest: validate (or synthesize a clean fallback),
# voice + word timestamps, typecheck, Remotion render, -14 LUFS polish, probe.
# A stalled or unhelpful agent can therefore never leave out/ empty.
#
# Env: TOPIC, FORMAT_IN (9:16|16:9), WORKDIR (default /tmp/video_work), CHROME_BIN.

set -uo pipefail

WORKDIR="${WORKDIR:-/tmp/video_work}"
TOPIC="${TOPIC:-}"
FORMAT_IN="${FORMAT_IN:-9:16}"

log() { echo "VIDEO_BUILD: $*"; }
fail() { echo "VIDEO_BUILD_FAIL: $*" >&2; exit 1; }

[ -d "$WORKDIR" ] || fail "work dir missing: $WORKDIR"
cd "$WORKDIR" || fail "cannot cd $WORKDIR"
mkdir -p public out

[ -s video_audio.py ] || fail "video_audio.py missing in $WORKDIR"
[ -f src/index.ts ] || fail "Remotion entry src/index.ts missing"

log "start topic_len=${#TOPIC} format=${FORMAT_IN}"

# ---------------------------------------------------------------------------
# 1. Storyboard: validate, sanitize media, or synthesize a fallback from TOPIC.
# ---------------------------------------------------------------------------
TOPIC="$TOPIC" python3 - <<'PY' || fail "storyboard step"
import json, os, re, sys, tempfile

path = "public/storyboard.json"
topic = os.environ.get("TOPIC", "").strip()

DEFAULT_PALETTE = ["#070b12", "#12203c", "#22d3ee", "#a78bfa"]


def clean_text(value):
    return " ".join(str(value or "").split())


def is_meta(sentence):
    low = sentence.lower()
    markers = ("start with", "end with", "animate", "make it", "keep it",
               "use a", "use bold", "hook:", "cta:")
    return any(m in low for m in markers)


def sentences(text):
    parts = re.split(r"(?<=[.!?])\s+|\s+[—–]\s+", text)
    return [clean_text(p).rstrip(".!?") for p in parts if clean_text(p)]


def fallback(topic):
    body = re.sub(r"^\s*(mind-blowing\s+)?\d+\s*-?\s*second\s+reel\s*:\s*", "",
                  topic, flags=re.I)
    body = re.sub(r"^\s*(make|create|produce)\s+(a|an)\s+[^:]{0,60}:\s*", "",
                  body, flags=re.I)
    cand = [s for s in sentences(body) if not is_meta(s)]
    if not cand:
        cand = [clean_text(body) or "A fact worth knowing"]

    seen, uniq = set(), []
    for text in cand:
        key = text.lower()
        if key not in seen:
            seen.add(key)
            uniq.append(text)
    cand = uniq

    hook = cand[0][:110] or "Here is a fact that breaks your sense of scale"
    # Start the narration with the hook idea, then add the remaining claims.
    scenes = []
    words = hook.split()
    for chunk in [words[i:i + 6] for i in range(0, len(words), 6)][:3]:
        text = " ".join(chunk)
        if text:
            scenes.append({"text": text})
        if len(scenes) >= 3:
            break
    for text in cand[1:5]:
        if text and all(text.lower() != s["text"].lower() for s in scenes):
            scenes.append({"text": text[:120]})
        if len(scenes) >= 5:
            break
    fillers = ["Here is the scale that matters.",
               "That is how extreme the universe gets.",
               "Follow for more facts like this."]
    while len(scenes) < 3 or (len(scenes) < 5 and
                              sum(len(s["text"].split()) for s in scenes) < 24):
        existing = {s["text"].lower() for s in scenes}
        pick = next((f for f in fillers if f.lower() not in existing), None)
        if not pick:
            break
        scenes.append({"text": pick})
    title_words = " ".join(hook.split()[:4]) or "Did you know"
    return {
        "title": title_words,
        "hook": hook,
        "cta": "Follow for more facts like this.",
        "palette": DEFAULT_PALETTE,
        "scenes": scenes,
    }


def normalise(data, source):
    if not isinstance(data, dict):
        raise ValueError("not an object")
    scenes_in = data.get("scenes")
    if not isinstance(scenes_in, list) or not scenes_in:
        raise ValueError("no scenes")
    scenes = []
    for item in scenes_in[:6]:
        if not isinstance(item, dict):
            continue
        text = clean_text(item.get("text"))
        if not text:
            continue
        scene = {"text": text}
        kicker = clean_text(item.get("kicker"))
        if kicker:
            scene["kicker"] = kicker[:12]
        highlights = item.get("highlight")
        if isinstance(highlights, list):
            keep = [clean_text(h) for h in highlights if clean_text(h)]
            keep = [h for h in keep if h.lower() in text.lower()][:3]
            if keep:
                scene["highlight"] = keep
        media = item.get("media")
        if isinstance(media, dict):
            mtype = str(media.get("type") or "").lower()
            src = str(media.get("src") or "").strip().lstrip("/")
            if mtype in ("video", "image") and src and os.path.isfile(os.path.join("public", src)):
                scene["media"] = {"type": mtype, "src": src}
            elif src:
                print("STORYBOARD_WARN: dropped missing media %r" % src, file=sys.stderr)
        scenes.append(scene)
    if not scenes:
        raise ValueError("no usable scenes")

    palette = data.get("palette")
    if not isinstance(palette, list) or len([p for p in palette if isinstance(p, str)]) < 3:
        palette = DEFAULT_PALETTE
    else:
        palette = [str(p) for p in palette][:4]
        while len(palette) < 4:
            palette.append(DEFAULT_PALETTE[len(palette)])

    hook = clean_text(data.get("hook")) or scenes[0]["text"]
    title = clean_text(data.get("title")) or " ".join(hook.split()[:4]) or "Did you know"
    cta = clean_text(data.get("cta")) or "Follow for more."
    print("STORYBOARD_OK source=%s scenes=%d" % (source, len(scenes)), file=sys.stderr)
    return {"title": title, "hook": hook, "cta": cta, "palette": palette, "scenes": scenes}


data = None
TEMPLATE_SCENES = {
    "boots in seconds, not minutes",
    "16 gb runners do the heavy work",
    "same repo, same tools, zero setup",
}
if os.path.isfile(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        texts = set()
        if isinstance(raw, dict) and isinstance(raw.get("scenes"), list):
            for item in raw["scenes"]:
                if isinstance(item, dict):
                    texts.add(clean_text(item.get("text")).lower())
        if len(texts & TEMPLATE_SCENES) >= 2:
            raise ValueError("template storyboard untouched")
        data = normalise(raw, "agent")
    except Exception as exc:
        print("STORYBOARD_WARN: agent storyboard invalid (%s); using fallback" % exc,
              file=sys.stderr)
        data = None
if data is None:
    data = normalise(fallback(topic), "fallback")
    print("STORYBOARD_FALLBACK", file=sys.stderr)
    print("WARN: fallback_storyboard_used", file=sys.stderr)

fd, tmp = tempfile.mkstemp(dir="public", prefix="storyboard.", suffix=".json")
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    json.dump(data, fh, ensure_ascii=False, indent=1)
    fh.write("\n")
os.replace(tmp, path)
PY

# ---------------------------------------------------------------------------
# 2. Script: keep a real agent script, otherwise derive one from the storyboard.
# ---------------------------------------------------------------------------
python3 - <<'PY' || fail "script step"
import json, os, sys

script_path = "script.txt"
text = ""
if os.path.isfile(script_path):
    with open(script_path, "r", encoding="utf-8") as fh:
        text = " ".join(fh.read().split())
if len(text) < 12:
    with open("public/storyboard.json", "r", encoding="utf-8") as fh:
        story = json.load(fh)
    parts = [s.get("text", "") for s in story.get("scenes", [])]
    parts.append(story.get("cta", ""))
    seen, uniq = set(), []
    for part in parts:
        part = " ".join(str(part or "").split())
        key = part.lower()
        if part and key not in seen:
            seen.add(key)
            uniq.append(part)
    text = " ".join(uniq).strip()
    if len(text) < 12:
        text = " ".join(str(story.get("hook") or "").split()).strip()
    if len(text) < 12:
        print("SCRIPT_FAIL: nothing usable to narrate", file=sys.stderr)
        sys.exit(1)
    with open(script_path, "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    print("SCRIPT_FALLBACK words=%d" % len(text.split()), file=sys.stderr)
else:
    print("SCRIPT_OK words=%d" % len(text.split()), file=sys.stderr)
PY

# ---------------------------------------------------------------------------
# 3. Optional music bed: prefer a file that looks like BGM, else first audio.
# ---------------------------------------------------------------------------
BGM=""
if [ -d public/assets ]; then
  BGM="$(find public/assets -maxdepth 1 -type f \
      \( -iname '*.mp3' -o -iname '*.wav' -o -iname '*.m4a' -o -iname '*.aac' -o -iname '*.ogg' \) \
      | sort | { grep -iE 'bgm|music|bed' || true; } | head -n 1)"
  if [ -z "$BGM" ]; then
    BGM="$(find public/assets -maxdepth 1 -type f \
      \( -iname '*.mp3' -o -iname '*.wav' -o -iname '*.m4a' -o -iname '*.aac' -o -iname '*.ogg' \) \
      | sort | head -n 1)"
  fi
fi
if [ -n "$BGM" ]; then log "bgm=$(basename "$BGM")"; else log "bgm=none"; fi

# ---------------------------------------------------------------------------
# 4. Voice + word timestamps (3 attempts; edge-tts is a network service).
# ---------------------------------------------------------------------------
AUDIO_OK=0
for attempt in 1 2 3; do
  log "tts attempt ${attempt}/3"
  if [ -n "$BGM" ]; then
    python3 video_audio.py --script script.txt --out-dir public --bgm "$BGM" && AUDIO_OK=1 && break
  else
    python3 video_audio.py --script script.txt --out-dir public && AUDIO_OK=1 && break
  fi
  log "tts attempt ${attempt} failed"
  sleep 5
done
[ "$AUDIO_OK" -eq 1 ] || fail "tts failed after 3 attempts"
[ -s public/voice.mp3 ] || fail "voice.mp3 missing after tts"
[ -s public/words.json ] || fail "words.json missing after tts"
log "audio bytes=$(wc -c < public/voice.mp3) words=$(python3 -c 'import json;print(len(json.load(open("public/words.json"))))')"

# ---------------------------------------------------------------------------
# 5. Typecheck. The agent may have broken the look, so fall back to the
#    pristine template sources once instead of shipping nothing.
# ---------------------------------------------------------------------------
if ! npx tsc --noEmit > /tmp/video_tsc.log 2>&1; then
  log "tsc failed; see /tmp/video_tsc.log"
  head -n 20 /tmp/video_tsc.log >&2 || true
  if [ -n "${PRISTINE_SRC:-}" ] && [ -d "$PRISTINE_SRC" ]; then
    log "restoring pristine src from $PRISTINE_SRC"
    rm -rf src
    cp -a "$PRISTINE_SRC" src
    npx tsc --noEmit > /tmp/video_tsc.log 2>&1 || {
      head -n 20 /tmp/video_tsc.log >&2 || true
      fail "tsc --noEmit after pristine restore"
    }
    log "tsc ok after pristine restore"
  else
    fail "tsc --noEmit"
  fi
else
  log "tsc ok"
fi

# ---------------------------------------------------------------------------
# 6. Render (one retry after a clean slate), then loudness polish.
# ---------------------------------------------------------------------------
# Root.tsx defaults to 9:16 but reads props.format for both size and layout, so
# always pass the exact requested aspect ratio.
FORMAT="$(printf '%s' "${FORMAT_IN:-9:16}" | tr -d '[:space:]')"
case "$FORMAT" in
  9:16|16:9) : ;;
  *) FORMAT="9:16" ;;
esac
PROPS_JSON="{\"format\":\"$FORMAT\"}"
log "render_format=$FORMAT props=$PROPS_JSON"

CHROME_FLAG=""
[ -n "${CHROME_BIN:-}" ] && CHROME_FLAG="--browser-executable=$CHROME_BIN"

RENDER_OK=0
for attempt in 1 2; do
  rm -f out/raw.mp4
  log "render attempt ${attempt}/2"
  if npx remotion render src/index.ts MainVideo out/raw.mp4 \
      --concurrency=3 --props="$PROPS_JSON" $CHROME_FLAG \
      > /tmp/video_render.log 2>&1; then
    RENDER_OK=1
    break
  fi
  log "render attempt ${attempt} failed"
  tail -n 15 /tmp/video_render.log >&2 || true
done
[ "$RENDER_OK" -eq 1 ] || fail "remotion render"
[ -s out/raw.mp4 ] || fail "out/raw.mp4 missing after render"

if ffmpeg -hide_banner -loglevel error -y -i out/raw.mp4 \
    -af "loudnorm=I=-14:TP=-1.5:LRA=11" -c:v copy out/final.mp4; then
  log "loudnorm ok"
else
  log "loudnorm failed; keeping raw video"
  cp -f out/raw.mp4 out/final.mp4 || fail "cannot write final.mp4"
fi

# ---------------------------------------------------------------------------
# 7. Probe: a real video+audio pair, longer than a second.
# ---------------------------------------------------------------------------
PROBE="$(ffprobe -v error -print_format json -show_format -show_streams out/final.mp4 2>/dev/null || true)"
PROBE_JSON="$PROBE" python3 - <<'PY' || fail "ffprobe verification"
import json, os, sys

try:
    data = json.loads(os.environ.get("PROBE_JSON") or "{}")
except Exception:
    data = {}
streams = data.get("streams") or []
video = [s for s in streams if s.get("codec_type") == "video"]
audio = [s for s in streams if s.get("codec_type") == "audio"]
dur = float((data.get("format") or {}).get("duration") or 0)
w = video[0].get("width") if video else 0
h = video[0].get("height") if video else 0
print("VIDEO_BUILD_PROBE duration=%.2fs video=%d audio=%d res=%sx%s" % (dur, len(video), len(audio), w, h))
if not video or not audio or dur <= 1.0:
    print("VIDEO_BUILD_FAIL: invalid streams", file=sys.stderr)
    sys.exit(1)
PY

BYTES="$(wc -c < out/final.mp4 | tr -d ' ')"
[ "${BYTES:-0}" -gt 0 ] || fail "final.mp4 is empty"
log "done final.mp4 bytes=${BYTES}"
echo "VIDEO_BUILD_OK bytes=${BYTES}"
