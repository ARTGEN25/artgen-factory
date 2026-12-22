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
# Step 6: PREVIEW_ONLY=1 stops after a fast low-res out/preview.mp4 and exits 0;
# STAGE=edit_only|build_only|all tags learnings. Learnings flow through
# learn.py --domain video, learn_select.py --domain video and
# learn_sync.py --domain video.

set -uo pipefail

WORKDIR="${WORKDIR:-/tmp/video_work}"
TOPIC="${TOPIC:-}"
FORMAT_IN="${FORMAT_IN:-9:16}"
BUILD_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

log() { echo "VIDEO_BUILD: $*"; }
fail() { echo "VIDEO_BUILD_FAIL: $*" >&2; exit 1; }

# Throttled structured progress (best effort; never prints secrets/URLs).
progress_emit() {
  local stage="$1" idx="$2" total="$3" label="$4" tier="${5:-fast}"
  local helper="$BUILD_SCRIPT_DIR/progress_emit.sh"
  [ -f "$helper" ] || return 0
  TASK_ID="${TASK_ID:-}" APPS_SCRIPT_URL="${APPS_SCRIPT_URL:-}" \
    APPS_SCRIPT_TOKEN="${APPS_SCRIPT_TOKEN:-}" \
    bash "$helper" "$stage" "$idx" "$total" "$label" "$tier" >/dev/null 2>&1 || true
}

STAGE="${STAGE:-edit_only}"
PREVIEW_ONLY="${PREVIEW_ONLY:-0}"

[ -d "$WORKDIR" ] || fail "work dir missing: $WORKDIR"
cd "$WORKDIR" || fail "cannot cd $WORKDIR"
mkdir -p public out

[ -s video_audio.py ] || fail "video_audio.py missing in $WORKDIR"
[ -f src/index.ts ] || fail "Remotion entry src/index.ts missing"

log "start topic_len=${#TOPIC} format=${FORMAT_IN} stage=${STAGE} preview_only=${PREVIEW_ONLY}"
# Never report RUNNING:asset_sourcing for a build_only restore/preview pass;
# the progress label must match what this stage is actually doing.
if [ "${PREVIEW_ONLY:-0}" = "1" ]; then
  progress_emit storyboard_preview 1 4 storyboard_preview fast
elif [ "${STAGE:-edit_only}" = "build_only" ]; then
  progress_emit final_render 1 4 final_render fast
else
  progress_emit asset_sourcing 1 4 asset_sourcing fast
fi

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
        # Even a fallback reel gets real 3D artwork from ZeroGPU.
        if index < 2:
            scene["visual_prompt"] = (
                "cinematic 3D Pixar-style scene illustrating: %s"
                % (hook if index == 0 else topic or hook)
            )[:300]
        if index == 0:
            scene["hero"] = True
            scene["blender_3d"] = True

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

        # AI visual contract (hf_visuals.py / kaggle_3d.py).
        visual_prompt = clean_text(item.get("visual_prompt"))
        if visual_prompt:
            scene["visual_prompt"] = visual_prompt[:400]

        if item.get("hero") is True:
            scene["hero"] = True

        blender = item.get("blender_3d")
        if blender is True:
            scene["blender_3d"] = True
        elif isinstance(blender, str) and blender.strip().lower() not in ("", "false", "no", "0"):
            scene["blender_3d"] = blender.strip().lower()[:24]

        hud = item.get("hud")
        if isinstance(hud, dict):
            entry = {}
            for hkey in ("badge", "title", "unit", "icon"):
                hval = clean_text(hud.get(hkey))
                if hval:
                    entry[hkey] = hval[:60]
            hstat = as_num(hud.get("stat"))
            if hstat is not None:
                entry["stat"] = hstat
            if entry:
                scene["hud"] = entry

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
# 5. Smart visual pipeline: asset cache -> Credit_Ledger free web-AI ->
#    HF ZeroGPU -> Kaggle T4 -> stock -> procedural. asset_sourcing.py owns
#    the tier order, validates every candidate with visual_check.py, consumes
#    credit only after validation, and persists routing telemetry
#    (gpu_route/cache_hits/web_ai_hits/asset_sources) into /tmp/artgen_diag.json.
#    A pre-warmed profile/Control-Plane env (CP_URL/CP_TOKEN_FILE) is used as
#    inherited; when absent or paused the router fails fast to the GPU/stock/
#    procedural tiers. Remaining storyboard scenes still get the deterministic
#    HF/Kaggle fill, and the procedural fallback guarantees a moving frame.
# ---------------------------------------------------------------------------
# Typecheck first: a broken TSX must fail before spending any visual quota.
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

DIAG_PATH="${ARTGEN_DIAG_PATH:-/tmp/artgen_diag.json}"
ROUTER_RESULT=/tmp/asset_sourcing_result.json
ROUTER_LOG=/tmp/asset_sourcing.log
ROUTER_PY=""
if [ -f asset_sourcing.py ]; then
  ROUTER_PY="$(pwd)/asset_sourcing.py"
elif [ -f "$BUILD_SCRIPT_DIR/asset_sourcing.py" ]; then
  ROUTER_PY="$BUILD_SCRIPT_DIR/asset_sourcing.py"
fi
ROUTER_ROUTE=""
ROUTER_GPU_ROUTE=""
ROUTER_CACHE_HITS=0
ROUTER_WEB_AI_HITS=0
ROUTER_ASSET_SOURCES="{}"
ROUTER_TRIED_HF=0
ROUTER_TRIED_KAGGLE=0

# Pre-warmed profile/CP env is inherited when enabled; never await a paused CP.
if [ -n "${CP_TOKEN_FILE:-}" ] && [ -f "$CP_TOKEN_FILE" ] && [ -z "${CP_URL:-}" ]; then
  export CP_URL="http://127.0.0.1:6081"
fi

if [ -n "$ROUTER_PY" ]; then
  ROUTER_REUSE_FLAG=""
  if [ "${STAGE:-edit_only}" = "build_only" ] || [ "${CHECKPOINT_RESTORED:-0}" = "1" ]; then
    ROUTER_REUSE_FLAG="--reuse-existing"
  fi
  log "asset_sourcing start reuse_existing=${ROUTER_REUSE_FLAG:+1}"
  rm -f "$ROUTER_RESULT"
  if ARTGEN_DIAG_PATH="$DIAG_PATH" \
     timeout -k 15 "${ASSET_SOURCING_TIMEOUT_SEC:-2400}" \
     python3 "$ROUTER_PY" \
       --topic "$TOPIC" --aspect "$FORMAT_IN" \
       --style "${VISUAL_STYLE:-3D Pixar-style cinematic}" \
       --work-dir "$WORKDIR" --out-dir "$WORKDIR/public" \
       --storyboard "$WORKDIR/public/storyboard.json" \
       --result-json "$ROUTER_RESULT" --diag "$DIAG_PATH" \
       $ROUTER_REUSE_FLAG \
       > "$ROUTER_LOG" 2>&1; then
    :
  else
    log "asset_sourcing failed (non-fatal); continuing fallback pipeline"
  fi
  grep -aE "ASSET_SOURCING_|HF_|KAGGLE_|STOCK_|PROCEDURAL_|CP_|SITE_TIMEOUT" \
    "$ROUTER_LOG" | tail -n 12 || true
else
  echo "ASSET_SOURCING_SKIP reason=module_missing" > "$ROUTER_LOG"
  log "asset_sourcing.py missing; using legacy GPU fill"
fi

if [ -s "$ROUTER_RESULT" ]; then
  eval "$(python3 - "$ROUTER_RESULT" <<'PY'
import json, shlex, sys
try:
    r = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    r = {}
if not isinstance(r, dict):
    r = {}
attempts = r.get("attempts") if isinstance(r.get("attempts"), list) else []
tiers = set()
for item in attempts:
    if isinstance(item, dict) and str(item.get("tier") or "").strip():
        tiers.add(str(item.get("tier")).strip())
sources = r.get("asset_sources") if isinstance(r.get("asset_sources"), dict) else {}
print("ROUTER_ROUTE=%s" % shlex.quote(str(r.get("route") or "")))
print("ROUTER_GPU_ROUTE=%s" % shlex.quote(str(r.get("gpu_route") or r.get("route") or "")))
print("ROUTER_CACHE_HITS=%d" % int(r.get("cache_hits") or 0))
print("ROUTER_WEB_AI_HITS=%d" % int(r.get("web_ai_hits") or 0))
print("ROUTER_ASSET_SOURCES=%s" % shlex.quote(json.dumps(sources, sort_keys=True, separators=(",", ":"))))
print("ROUTER_TRIED_HF=%d" % (1 if "hf_zerogpu" in tiers else 0))
print("ROUTER_TRIED_KAGGLE=%d" % (1 if "kaggle_t4" in tiers else 0))
PY
)"
  log "asset_route=${ROUTER_ROUTE:-none} cache_hits=$ROUTER_CACHE_HITS web_ai_hits=$ROUTER_WEB_AI_HITS tried_hf=$ROUTER_TRIED_HF tried_kaggle=$ROUTER_TRIED_KAGGLE sources=$ROUTER_ASSET_SOURCES"
else
  log "asset_route none (router result missing)"
fi

# Gate every HF/legacy still. Black/white/HTML files are deleted here so the
# assembler can never pick them up; Kaggle then sees those scenes as missing.
if [ -f visual_check.py ] && [ -d public/assets ]; then
  python3 visual_check.py sweep --kind image --dir public/assets --prefix hf_scene_ \
    > /tmp/visual_check_hf.log 2>&1 || true
  python3 visual_check.py sweep --kind video --dir public/assets --prefix hf_scene_ \
    > /tmp/visual_check_i2v.log 2>&1 || true
  grep -aE "VISUAL_CHECK=REJECT|VISUAL_CHECK_SWEEP|VISUAL_REMOVED" \
    /tmp/visual_check_hf.log /tmp/visual_check_i2v.log | tail -n 8 || true
fi

vis_plan() {
  python3 - <<'PY'
import json, os
try:
    story = json.load(open("public/storyboard.json", encoding="utf-8"))
except Exception:
    story = {}
scenes = story.get("scenes") or []
prompts = [i for i, s in enumerate(scenes)
           if isinstance(s, dict) and str(s.get("visual_prompt") or "").strip()]

def scene_ok(i, scene):
    media = scene.get("media") if isinstance(scene, dict) else None
    if isinstance(media, dict):
        src = str(media.get("src") or "").strip().lstrip("/")
        if src:
            for base in ("public", "."):
                if os.path.isfile(os.path.join(base, src)):
                    return True
    for name in ("hf_scene_%d.png" % i, "hf_scene_%d.mp4" % i):
        if os.path.isfile(os.path.join("public", "assets", name)):
            return True
    return False

valid = sum(1 for i in prompts if scene_ok(i, scenes[i]))
blender = 1 if (story.get("blender_3d") is True or any(
    isinstance(s, dict) and s.get("blender_3d") for s in scenes)) else 0
proc = os.path.join("public", "assets", "proc_fallback.mp4")
has_proc = 1 if (os.path.isfile(proc) and os.path.getsize(proc) > 4096) else 0
print("SCENES_WITH_PROMPT=%d" % len(prompts))
print("HF_VALID_IMAGES=%d" % valid)
print("MISSING_VISUALS=%d" % max(0, len(prompts) - valid))
print("BLENDER_WANTED=%d" % blender)
print("HAS_PROCEDURAL=%d" % has_proc)
PY
}

eval "$(vis_plan)"
log "VIS_PLAN valid=${HF_VALID_IMAGES} missing=${MISSING_VISUALS} blender=${BLENDER_WANTED} router=${ROUTER_ROUTE:-none}"

# Fill remaining storyboard scenes with HF ZeroGPU unless the router already
# attempted HF for this build.
if [ "${MISSING_VISUALS:-0}" -gt 0 ] && [ "$ROUTER_TRIED_HF" -eq 0 ] && [ -f hf_visuals.py ]; then
  log "hf_visuals fill start (valid=${HF_VALID_IMAGES} missing=${MISSING_VISUALS})"
  timeout -k 10 "${HF_FILL_TIMEOUT_SEC:-420}" python3 hf_visuals.py > /tmp/hf_visuals.log 2>&1 \
    || log "hf_visuals worker failed (non-fatal)"
  grep -aE 'HF_FLUX_IMAGES=|HF_I2V_CLIPS=|HF_VISUALS_SKIP|HF_SCENE_SKIP|HF_IMAGE_KEEP' \
    /tmp/hf_visuals.log | tail -n 3 || true
  if [ -f visual_check.py ] && [ -d public/assets ]; then
    python3 visual_check.py sweep --kind image --dir public/assets --prefix hf_scene_ \
      > /tmp/visual_check_hf.log 2>&1 || true
    python3 visual_check.py sweep --kind video --dir public/assets --prefix hf_scene_ \
      > /tmp/visual_check_i2v.log 2>&1 || true
    grep -aE "VISUAL_CHECK=REJECT|VISUAL_CHECK_SWEEP|VISUAL_REMOVED" \
      /tmp/visual_check_hf.log /tmp/visual_check_i2v.log | tail -n 8 || true
  fi
  eval "$(vis_plan)"
elif [ "$ROUTER_TRIED_HF" -eq 1 ]; then
  log "hf_visuals fill skip reason=already_ran"
else
  log "hf_visuals fill skip reason=no_missing_images valid=${HF_VALID_IMAGES}"
fi

KAGGLE_ROUTE="NONE"
NEED_KAGGLE=0
[ "${MISSING_VISUALS:-0}" -ge 2 ] && NEED_KAGGLE=1
[ "${HF_VALID_IMAGES:-0}" -lt 2 ] && [ "${MISSING_VISUALS:-0}" -gt 0 ] && NEED_KAGGLE=1
[ "${BLENDER_WANTED:-0}" -eq 1 ] && NEED_KAGGLE=1

# Restored checkpoint visuals are authoritative for build_only (or any
# checkpoint resume): optional Blender must not turn a finished visual set into
# a 12+ minute Kaggle queue wait.
ROUTER_REUSED_CHECKPOINT=0
if [ "${ROUTER_ROUTE:-}" = "checkpoint" ] && [ "${MISSING_VISUALS:-0}" -eq 0 ]; then
  ROUTER_REUSED_CHECKPOINT=1
  NEED_KAGGLE=0
  log "checkpoint_assets_reused scenes=${ROUTER_ASSET_SOURCES:-none} skip=kaggle_optional_blender"
fi

if [ "$ROUTER_TRIED_KAGGLE" -eq 1 ]; then
  NEED_KAGGLE=0
  KAGGLE_ROUTE="$(head -n 1 /tmp/gpu_route_kaggle.txt 2>/dev/null || echo NONE)"
  [ -n "$KAGGLE_ROUTE" ] || KAGGLE_ROUTE="NONE"
  log "kaggle_visuals skip reason=already_ran route=$KAGGLE_ROUTE"
fi

if [ "$NEED_KAGGLE" -eq 1 ] && [ -f kaggle_visuals.py ]; then
  log "kaggle_visuals start (valid=${HF_VALID_IMAGES} missing=${MISSING_VISUALS} blender=${BLENDER_WANTED})"
  timeout -k 10 "${KAGGLE_FILL_TIMEOUT_SEC:-1140}" python3 kaggle_visuals.py > /tmp/kaggle_visuals.log 2>&1 \
    || log "kaggle_visuals failed (non-fatal)"
  grep -aE "KAGGLE_VISUALS|GPU_ROUTE|KAGGLE_3D_CLEANED|SDXL_|BLENDER_" \
    /tmp/kaggle_visuals.log | tail -n 14 || true
  KAGGLE_ROUTE="$(head -n 1 /tmp/gpu_route_kaggle.txt 2>/dev/null || echo NONE)"
  [ -n "$KAGGLE_ROUTE" ] || KAGGLE_ROUTE="NONE"
elif [ "$NEED_KAGGLE" -eq 1 ]; then
  log "kaggle_visuals.py missing; skipping GPU fill"
elif [ "$ROUTER_REUSED_CHECKPOINT" -eq 1 ]; then
  log "kaggle_visuals skip reason=checkpoint_assets_reused"
elif [ "$ROUTER_TRIED_KAGGLE" -eq 0 ]; then
  log "kaggle_visuals skip reason=enough_images valid=${HF_VALID_IMAGES}"
fi

# Re-gate everything (HF + Kaggle share the hf_scene_<i>.png naming).
if [ -f visual_check.py ] && [ -d public/assets ]; then
  python3 visual_check.py sweep --kind image --dir public/assets --prefix hf_scene_ \
    > /tmp/visual_check_all.log 2>&1 || true
  python3 visual_check.py sweep --kind video --dir public/assets --prefix kaggle_3d \
    > /tmp/visual_check_video.log 2>&1 || true
  grep -aE "VISUAL_CHECK_SWEEP|VISUAL_REMOVED" \
    /tmp/visual_check_all.log /tmp/visual_check_video.log | tail -n 8 || true
fi

eval "$(vis_plan)"
log "VIS_FINAL valid=${HF_VALID_IMAGES} missing=${MISSING_VISUALS} kaggle=${KAGGLE_ROUTE}"

KAGGLE_BLENDER=0
case "$KAGGLE_ROUTE" in
  *BLENDER*) KAGGLE_BLENDER=1 ;;
esac

# Last resort: every upstream route delivered nothing. Never ship a flat frame.
if [ "${HF_VALID_IMAGES:-0}" -eq 0 ] && [ "$KAGGLE_BLENDER" -eq 0 ] && [ "${HAS_PROCEDURAL:-0}" -eq 0 ]; then
  if [ -f procedural_fallback.py ]; then
    log "visual fallback: procedural animated starfield"
    timeout -k 10 "${PROCEDURAL_TIMEOUT_SEC:-300}" python3 procedural_fallback.py \
      --out public/assets/proc_fallback.mp4 \
      > /tmp/procedural_fallback.log 2>&1 || true
    grep -aE "PROCEDURAL_" /tmp/procedural_fallback.log | tail -n 3 || true
  else
    log "procedural_fallback.py missing; assembler keeps palette gradient"
  fi
fi

GPU_ROUTE=""
if [ -n "${ROUTER_GPU_ROUTE:-}" ] && [ -n "${ROUTER_ROUTE:-}" ]; then
  GPU_ROUTE="$ROUTER_GPU_ROUTE"
elif [ "${HF_VALID_IMAGES:-0}" -gt 0 ]; then
  case "$KAGGLE_ROUTE" in
    KAGGLE_*) GPU_ROUTE="HF_FLUX+$KAGGLE_ROUTE" ;;
    *) GPU_ROUTE="HF_FLUX" ;;
  esac
elif [ "$KAGGLE_ROUTE" != "NONE" ] && [ "$KAGGLE_ROUTE" != "GONE" ]; then
  GPU_ROUTE="$KAGGLE_ROUTE"
else
  GPU_ROUTE="PROCEDURAL"
fi
log "VISUAL_ROUTE=$GPU_ROUTE cache_hits=${ROUTER_CACHE_HITS:-0} web_ai_hits=${ROUTER_WEB_AI_HITS:-0} sources=$ROUTER_ASSET_SOURCES"

# Persist the route next to the failure code without overwriting it, and
# guarantee the optional Step-5 telemetry keys exist for TASK_RESULT.
GPU_ROUTE="$GPU_ROUTE" \
ROUTER_CACHE_HITS="$ROUTER_CACHE_HITS" \
ROUTER_WEB_AI_HITS="$ROUTER_WEB_AI_HITS" \
ROUTER_ASSET_SOURCES="$ROUTER_ASSET_SOURCES" \
ARTGEN_DIAG_PATH="$DIAG_PATH" python3 - <<'PY' || true
import json, os, time
path = os.environ.get("ARTGEN_DIAG_PATH", "/tmp/artgen_diag.json")
try:
    data = json.load(open(path, encoding="utf-8")) if os.path.isfile(path) else {}
except Exception:
    data = {}
if not isinstance(data, dict):
    data = {}
data["gpu_route"] = os.environ.get("GPU_ROUTE", "UNKNOWN")
data["gpu_route_final_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
try:
    cache_hits = int(os.environ.get("ROUTER_CACHE_HITS", "0") or 0)
except Exception:
    cache_hits = 0
try:
    web_ai_hits = int(os.environ.get("ROUTER_WEB_AI_HITS", "0") or 0)
except Exception:
    web_ai_hits = 0
try:
    sources = json.loads(os.environ.get("ROUTER_ASSET_SOURCES", "{}") or "{}")
except Exception:
    sources = {}
if not isinstance(sources, dict):
    sources = {}
if not isinstance(data.get("cache_hits"), int):
    data["cache_hits"] = cache_hits
if not isinstance(data.get("web_ai_hits"), int):
    data["web_ai_hits"] = web_ai_hits
if not isinstance(data.get("asset_sources"), dict):
    data["asset_sources"] = sources
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(data, fh, indent=2, sort_keys=True)
    fh.write("\n")
os.replace(tmp, path)
PY

if [ "${STAGE:-edit_only}" = "build_only" ]; then
  progress_emit final_render 2 4 final_render fast
else
  progress_emit storyboard_preview 2 4 storyboard_preview fast
fi

# ---------------------------------------------------------------------------
# 6. Transparent Remotion HUD cards (max three stills, one per distinct card).
# ---------------------------------------------------------------------------
CHROME_FLAG=""
[ -n "${CHROME_BIN:-}" ] && CHROME_FLAG="--browser-executable=$CHROME_BIN"

HUD_COUNT="$(python3 video_assemble.py hud-specs 2>/tmp/hud_specs.err || echo 0)"
case "$HUD_COUNT" in ''|*[!0-9]*) HUD_COUNT=0 ;; esac
log "hud_specs=${HUD_COUNT}"

mkdir -p out/hud
HUD_PIDS=()
i=0
while [ "$i" -lt "$HUD_COUNT" ]; do
  log "hud_still ${i}"
  ( npx remotion still src/index.ts HudCard "out/hud/hud_$i.png" \
      --props="/tmp/hud_spec_$i.json" --image-format=png --omit-background \
      --concurrency=1 $CHROME_FLAG > "/tmp/hud_$i.log" 2>&1 ) &
  HUD_PIDS+=($!)
  i=$((i + 1))
done
for pid in "${HUD_PIDS[@]:-}"; do
  [ -n "$pid" ] || continue
  wait "$pid" || log "hud still failed (non-fatal)"
done

HUD_OK=0
i=0
while [ "$i" -lt "$HUD_COUNT" ]; do
  if [ -s "out/hud/hud_$i.png" ]; then
    HUD_OK=$((HUD_OK + 1))
  else
    tail -n 6 "/tmp/hud_$i.log" >&2 || true
  fi
  i=$((i + 1))
done
log "REMOTION_HUD_CARDS=${HUD_OK}"

# Step 6 edit stage: stop after the low-res preview (storyboard approval gate).
if [ "${PREVIEW_ONLY:-0}" = "1" ]; then
  progress_emit assemble_preview 3 4 assemble_preview fast
  python3 video_assemble.py assemble --preview --preview-out out/preview.mp4 \
    || fail "ffmpeg preview assembly"
  [ -s out/preview.mp4 ] || fail "out/preview.mp4 missing after preview assembly"
  PREVIEW_BYTES="$(wc -c < out/preview.mp4 | tr -d ' ')"
  log "preview done preview.mp4 bytes=${PREVIEW_BYTES}"
  echo "VIDEO_PREVIEW_OK bytes=${PREVIEW_BYTES}"
  exit 0
fi

# ---------------------------------------------------------------------------
# 7. Fast FFmpeg master: per-scene segments -> 0.25s xfade -> HUD overlay ->
#    burned .ass karaoke captions -> narration mux. No full Remotion render.
# ---------------------------------------------------------------------------
progress_emit final_render 4 4 final_render fast
python3 video_assemble.py assemble || fail "ffmpeg master assembly"
[ -s out/final.mp4 ] || fail "out/final.mp4 missing after assembly"

# ---------------------------------------------------------------------------
# 8. Probe: a real video+audio pair, longer than a second.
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

# 9. Video-domain lesson capture (best effort; workflow publishes video.md with
#    learn_select.py / learn_sync.py --domain video).
if [ -f "$BUILD_SCRIPT_DIR/learn.py" ]; then
  python3 "$BUILD_SCRIPT_DIR/learn.py" --domain video \
    --build-log "${VIDEO_BUILD_LOG:-/tmp/video_build.log}" \
    --task-type video_studio --code "${VIDEO_CODE:-OK}" \
    --stage "${STAGE:-edit_only}" \
    --format "$FORMAT_IN" --style "${VISUAL_STYLE:-3D Pixar-style cinematic}" \
    --route "${GPU_ROUTE:-UNKNOWN}" --caption "burned_karaoke" \
    --pacing "hook_first" --mistake "${STAGE:-edit_only}" \
    --out "${ARTGEN_LESSONS_OUT:-/tmp/artgen_lessons.md}" \
    >/tmp/video_learn_build.log 2>&1 || true
fi

log "done final.mp4 bytes=${BYTES}"
echo "VIDEO_BUILD_OK bytes=${BYTES}"
