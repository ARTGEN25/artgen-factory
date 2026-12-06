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
import json, math, os, re, sys, tempfile

path = "public/storyboard.json"
topic = os.environ.get("TOPIC", "").strip()

DEFAULT_PALETTE = ["#070b12", "#12203c", "#22d3ee", "#a78bfa"]


def clean_text(value):
    return " ".join(str(value or "").split())


def as_num(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        try:
            num = float(value.replace(",", "").strip())
        except ValueError:
            return None
        return num if math.isfinite(num) else None
    return None


def is_meta(sentence):
    low = sentence.lower()
    markers = ("start with", "end with", "animate", "make it", "keep it",
               "use a", "use bold", "hook:", "cta:")
    return any(m in low for m in markers)


def sentences(text):
    parts = re.split(r"(?<=[.!?])\s+|\s+[—–]\s+", text)
    return [clean_text(p).rstrip(".!?") for p in parts if clean_text(p)]


def fallback(topic):
    body = topic
    if ":" in body and len(body.split(":", 1)[0]) <= 60:
        body = body.split(":", 1)[1]
    body = re.sub(r"^\s*(mind-blowing\s+)?\d+\s*-?\s*second\s+reel\s*:\s*", "",
                  body, flags=re.I)
    body = re.sub(r"^\s*(make|create|produce)\s+(a|an)\s+[^:]{0,60}:\s*", "",
                  body, flags=re.I)
    cand = [s for s in sentences(body) if not is_meta(s)]
    # A parenthetical often carries the one hard number the topic is about.
    cand += [clean_text(p) for p in re.findall(r"\(([^)]{4,80})\)", topic)
             if not is_meta(p)]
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

    def facts(text):
        found = []
        skip_units = {"s", "sec", "secs", "second", "seconds", "min", "mins",
                      "minute", "minutes", "bar", "bars", "card", "cards",
                      "scene", "scenes", "split", "chart", "charts"}
        for match in re.finditer(r"(?<![\w.])(\d[\d,]*(?:\.\d+)?)\s*[- ]?\s*([A-Za-z%]{0,12})", text):
            raw = match.group(1).replace(",", "")
            try:
                value = float(raw) if "." in raw else int(raw)
            except ValueError:
                continue
            unit = match.group(2).strip().lower()
            if unit in skip_units:
                continue
            if value <= 0:
                continue
            found.append((value, match.group(2).strip()))
        return found

    def versus(text):
        match = re.search(r"\b([A-Z][a-z]+)\s+vs\.?\s+([A-Z][a-z]+)\b", text)
        return (match.group(1), match.group(2)) if match else None

    numbers = facts(topic)
    pair = versus(topic)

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

    # Spread distinct layouts across the fallback so a stalled agent still gets
    # a designed mix instead of five identical text cards. The outro is reserved
    # for the callout first, then the opening gets the stat and a free middle
    # scene gets the chart, so no layout overwrites another.
    if len(scenes) >= 2:
        last = scenes[-1]
        last["layout"] = "callout"
        last["badge"] = "THE TAKEAWAY"
        bullets = [s["text"][:70] for s in scenes[:-1]][:3]
        if bullets:
            last["bullets"] = bullets

    if scenes and numbers:
        value, unit = numbers[0]
        scenes[0]["layout"] = "stat_counter"
        scenes[0]["stat_value"] = value
        if unit:
            scenes[0]["stat_unit"] = unit[:12]
        scenes[0]["stat_label"] = scenes[0]["text"][:90]
        scenes[0]["subtext"] = hook[:110]

    free = [s for s in scenes if "layout" not in s]
    if free and pair:
        target = free.pop(0)
        target["layout"] = "versus_split"
        target["left_label"] = pair[0]
        target["right_label"] = pair[1]

    if free and len(numbers) >= 2:
        target = free.pop(0)
        target["layout"] = "bar_chart"
        target["kicker"] = "SIZE COMPARISON"
        bars = []
        used = set()
        for value, unit in numbers[:4]:
            label = (unit or "value").strip() or "value"
            label = label[0].upper() + label[1:]
            while label.lower() in used:
                label += "*"
            used.add(label.lower())
            bars.append({"label": label[:24], "value": value})
        target["bars"] = bars

    # Motion-graphics defaults so a fallback still looks produced: a themed
    # object on the opener plus a Lucide badge on every scene, and the narrator
    # bot on with a mood that follows the arc.
    probe_text = (str(topic) + " " + hook).lower()
    if any(word in probe_text for word in ("planet", "solar", "jupiter", "saturn",
                                           "mars", "earth", "sun", "space", "galaxy")):
        opener_visual = "solar_planets"
    elif any(word in probe_text for word in ("brain", "neural", "ai ", "model", "intelligence")):
        opener_visual = "brain_ai"
    elif any(word in probe_text for word in ("rocket", "launch", "orbit", "spacex")):
        opener_visual = "rocket"
    elif any(word in probe_text for word in ("chip", "cpu", "gpu", "processor")):
        opener_visual = "cpu_chip"
    elif any(word in probe_text for word in ("second", "minute", "hour", "time", "fast")):
        opener_visual = "clock_time"
    elif any(word in probe_text for word in ("win", "best", "award", "record", "trophy")):
        opener_visual = "trophy"
    else:
        opener_visual = "earth_globe"

    icons = ["sparkles", "globe", "trending", "star", "zap"]
    moods = ["shocked", "explaining", "thinking", "explaining", "celebrating"]
    for index, scene in enumerate(scenes):
        if index == 0:
            scene["visual"] = opener_visual
        if index == 1 and "layout" in scene and scene["layout"] == "versus_split":
            scene["visual"] = "scale_balance"
        scene["icon"] = icons[index % len(icons)]
        scene["character"] = {"enabled": True, "mood": moods[index % len(moods)]}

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

        layout = str(item.get("layout") or "").strip().lower()
        if layout in ("card", "stat_counter", "versus_split", "bar_chart", "callout"):
            scene["layout"] = layout

        stat_value = as_num(item.get("stat_value"))
        if stat_value is not None:
            scene["stat_value"] = stat_value

        for key in ("stat_unit", "stat_label", "left_label", "left_value",
                    "right_label", "right_value", "vs_badge", "badge",
                    "broll_query"):
            value = clean_text(item.get(key))
            if value:
                scene[key] = value[:60]

        subtext = clean_text(item.get("subtext"))
        if subtext:
            scene["subtext"] = subtext[:140]

        visual = str(item.get("visual") or "").strip().lower()
        if visual in ("solar_planets", "earth_globe", "rocket", "brain_ai",
                      "scale_balance", "trophy", "cpu_chip", "clock_time"):
            scene["visual"] = visual

        icon = str(item.get("icon") or "").strip().lower()
        if icon in ("rocket", "star", "brain", "cpu", "globe", "zap", "flame",
                    "trophy", "clock", "sparkles", "trending", "shield",
                    "atom", "layers"):
            scene["icon"] = icon

        character = item.get("character")
        if isinstance(character, dict):
            entry = {}
            if character.get("enabled") is False:
                entry["enabled"] = False
            mood = str(character.get("mood") or "").strip().lower()
            if mood in ("shocked", "explaining", "celebrating", "thinking"):
                entry["mood"] = mood
            if entry:
                scene["character"] = entry

        bars_in = item.get("bars")
        if isinstance(bars_in, list):
            bars = []
            for bar in bars_in[:4]:
                if not isinstance(bar, dict):
                    continue
                label = clean_text(bar.get("label"))
                value = as_num(bar.get("value"))
                if not label or value is None:
                    continue
                entry = {"label": label[:24], "value": value}
                if bar.get("highlight") is True:
                    entry["highlight"] = True
                bars.append(entry)
            if len(bars) >= 2:
                scene["bars"] = bars

        bullets_in = item.get("bullets")
        if isinstance(bullets_in, list):
            bullets = [clean_text(b)[:70] for b in bullets_in if clean_text(b)][:3]
            if bullets:
                scene["bullets"] = bullets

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
# 1b. Optional free stock B-roll. Never fatal: no key or a bad clip leaves the
#     rich motion-graphics scene exactly as the agent designed it.
# ---------------------------------------------------------------------------
if [ -f stock_media.py ]; then
  python3 stock_media.py --storyboard public/storyboard.json --out-dir public \
    --format "${FORMAT_IN:-9:16}" > /tmp/stock_media.log 2>&1 || true
  grep -E "STOCK_(OK|SKIP|DONE)" /tmp/stock_media.log | tail -n 8 || true
  if grep -q "STOCK_OK" /tmp/stock_media.log; then
    echo "STOCK_MEDIA_WIRED $(grep -c 'STOCK_OK' /tmp/stock_media.log)"
  else
    echo "STOCK_MEDIA_WIRED 0"
  fi
else
  echo "STOCK_SKIP: stock_media.py not present"
fi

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

# Estimated scene cuts (the same hook/outro split MainVideo uses) so procedural
# whooshes land on transitions without a second TTS pass.
CUTS_MS="$(python3 - <<'PY'
import json, math
try:
    story = json.load(open("public/storyboard.json", encoding="utf-8"))
    words = len(open("script.txt", encoding="utf-8").read().split())
    scenes = max(1, min(6, len(story.get("scenes") or [])))
except Exception:
    raise SystemExit(0)
seconds = max(3.0, words / 2.4)
frames = max(30, math.ceil(seconds * 30) + 8)
hook = max(24, round(frames * 0.22))
outro = max(18, round(frames * 0.16))
per = max(scenes, frames - hook - outro) / scenes
print(",".join(str(int(round((hook + i * per) / 30 * 1000))) for i in range(1, scenes)))
PY
)"
log "scene_cuts_ms=${CUTS_MS:-none}"
AUDIO_FLAGS=()
if [ -z "$BGM" ]; then
  AUDIO_FLAGS+=(--with-sfx --with-ambient)
  [ -n "$CUTS_MS" ] && AUDIO_FLAGS+=(--scene-cuts-ms "$CUTS_MS")
fi

# ---------------------------------------------------------------------------
# 4. Voice + word timestamps (3 attempts; edge-tts is a network service).
# ---------------------------------------------------------------------------
AUDIO_OK=0
for attempt in 1 2 3; do
  log "tts attempt ${attempt}/3"
  if [ -n "$BGM" ]; then
    python3 video_audio.py --script script.txt --out-dir public --bgm "$BGM" && AUDIO_OK=1 && break
  else
    python3 video_audio.py --script script.txt --out-dir public "${AUDIO_FLAGS[@]}" && AUDIO_OK=1 && break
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

# Optional fast preview: VIDEO_QUALITY=fast halves the pixels and drops to 24fps
# without touching the default 1080x1920@30 benchmark path.
QUALITY_FLAGS=()
if [ "${VIDEO_QUALITY:-}" = "fast" ]; then
  if [ "$FORMAT" = "16:9" ]; then
    QUALITY_FLAGS+=(--width=1280 --height=720)
  else
    QUALITY_FLAGS+=(--width=720 --height=1280)
  fi
  QUALITY_FLAGS+=(--fps=24)
  log "quality=fast ${QUALITY_FLAGS[*]}"
else
  log "quality=default 1080x1920@30"
fi

CHROME_FLAG=""
[ -n "${CHROME_BIN:-}" ] && CHROME_FLAG="--browser-executable=$CHROME_BIN"

RENDER_OK=0
for attempt in 1 2; do
  rm -f out/raw.mp4
  log "render attempt ${attempt}/2"
  if npx remotion render src/index.ts MainVideo out/raw.mp4 \
      --concurrency=4 --image-format=jpeg --jpeg-quality=82 \
      --x264-preset=veryfast --props="$PROPS_JSON" \
      "${QUALITY_FLAGS[@]}" $CHROME_FLAG \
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
