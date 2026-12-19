#!/usr/bin/env python3
"""_shared/hf_visuals.py - storyboard -> ZeroGPU 3D artwork (+ optional I2V).

Reads public/storyboard.json and, for every scene that carries a
`visual_prompt`, generates a native-aspect 3D Pixar / cinematic still with
FLUX.1-schnell on Hugging Face ZeroGPU. For 1-2 `hero: true` AI scenes it also
tries a 3-5 s image-to-video clip with LTX-Video (distilled) and keeps the clip
only when ffprobe proves it is a real, longer-than-a-second video.

Everything is best-effort: a busy ZeroGPU queue, a moderation rejection or a
missing token leaves the storyboard's motion graphics in charge, and the build
still ships. Nothing here is allowed to fail the job.

Verified APIs (space app.py, 2026-12):
  black-forest-labs/FLUX.1-schnell   /infer
      (prompt, seed, randomize_seed, width, height, num_inference_steps)
      -> (image, seed); width/height 256..2048 step 32
  Lightricks/ltx-video-distilled     /image_to_video
      (prompt, negative_prompt, image, video, height, width, mode,
       duration, frames_to_use, seed, randomize_seed, guidance, improve_texture)
      -> (video, seed); 30fps, duration 0.3..8.5, dims multiple of 32

Outputs:
  public/assets/hf_scene_<i>.png|mp4   validated per-scene assets
  public/assets/hf_manifest.json       what was produced, so the build can log it

Markers: HF_FLUX_IMAGES=<n>, HF_I2V_CLIPS=<n>, HF_VISUALS_DONE.
"""

import json
import os
import shutil
import subprocess
import sys
import time

OUT_DIR = os.environ.get("HF_OUT_DIR", "public/assets")
STORYBOARD = os.environ.get("HF_STORYBOARD", "public/storyboard.json")
HF_TOKEN = os.environ.get("HF_TOKEN", "").strip()

FLUX_SPACE = "black-forest-labs/FLUX.1-schnell"
LTX_SPACE = "Lightricks/ltx-video-distilled"

# 9:16 native SDXL-ish sizes (multiples of 32) and 16:9 equivalents.
SIZES = {
    "9:16": [(768, 1344), (576, 1024)],
    "16:9": [(1344, 768), (1024, 576)],
}

STYLE = ("3D Pixar-style cinematic render, volumetric lighting, soft global "
         "illumination, glossy materials, shallow depth of field, ultra detailed, "
         "rich colors, dramatic rim light, 8k octane render")
NEGATIVE = ("text, watermark, logo, caption, subtitles, letters, low quality, "
            "blurry, deformed, extra limbs, flat 2d, ugly")

# FLUX.1-schnell runs a moderation pass before generation. Dramatic storyboard
# wording ("shocked", "exploding") can trip it, so a blocked prompt is retried
# with calm, unambiguous 3D space wording instead of shipping no visual at all.
SAFE_PROMPTS = (
    "3D Pixar-style cinematic render of glowing spheres and thin rings floating "
    "in deep space, soft blue and violet volumetric light, calm atmosphere, no text",
    "3D Pixar-style cinematic render of a small explorer figure in a glossy "
    "spacesuit looking at a giant luminous orb, warm rim light, no text",
    "3D Pixar-style cinematic render of luminous planets orbiting a bright glowing "
    "core, fine particle dust, shallow depth of field, no text",
)


def is_blocked(exc):
    text = str(exc).lower()
    return "content filter" in text or "blocked" in text or "moderation" in text


# Free ZeroGPU gives a small daily quota, and one LTX image-to-video call asks
# for 120 s of it. Once the quota is gone every further call fails instantly,
# so we stop instead of burning a minute on retries.
QUOTA = {"hit": False}


def is_quota(exc):
    text = str(exc).lower()
    return ("zerogpu" in text and ("quota" in text or "limit" in text)) or "gpu quota" in text


def log(msg):
    print(msg, flush=True)


def warn(msg):
    print("HF_WARN: %s" % msg, file=sys.stderr, flush=True)


def ffprobe_video_ok(path):
    """True only for a real video stream longer than one second."""
    if not os.path.isfile(path) or os.path.getsize(path) < 4096:
        return False
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", path],
            capture_output=True, text=True, timeout=60,
        )
        data = json.loads(out.stdout or "{}")
    except Exception as exc:
        warn("ffprobe failed: %s" % str(exc)[:120])
        return False
    streams = data.get("streams") or []
    video = [s for s in streams if s.get("codec_type") == "video"]
    if not video:
        warn("ffprobe: no video stream (%s)" % (out.stderr or "")[:110])
        return False
    durations = [float((data.get("format") or {}).get("duration") or 0)]
    for stream in video:
        for key in ("duration", "tags"):
            value = stream.get(key)
            if isinstance(value, dict):
                value = value.get("DURATION") or value.get("duration")
            try:
                durations.append(float(value))
            except Exception:
                pass
    return max(durations) > 1.0


def existing_still_ok(path):
    """True when a prior run already left a valid hf_scene_<i>.png."""
    if not os.path.isfile(path):
        return False
    try:
        if os.path.getsize(path) < 5120:
            return False
    except OSError:
        return False
    try:
        import visual_check
        ok, reason = visual_check.check_image(path)
        if ok:
            return True
        # Without Pillow locally only the size stub gate is knowable.
        if "pillow_missing" in str(reason):
            return True
        return False
    except Exception:
        return True


def scene_has_valid_media(scene, story_dir):
    """True when the storyboard scene already points at an existing asset."""
    media = scene.get("media") if isinstance(scene, dict) else None
    if not isinstance(media, dict):
        return False
    src = str(media.get("src") or "").strip().lstrip("/")
    if not src:
        return False
    for base in (story_dir, os.getcwd()):
        try:
            if base and os.path.isfile(os.path.join(base, src)):
                return True
        except OSError:
            continue
    return False


def load_scenes():
    try:
        with open(STORYBOARD, "r", encoding="utf-8") as fh:
            story = json.load(fh)
    except Exception as exc:
        warn("storyboard unreadable: %s" % str(exc)[:120])
        return [], "9:16"
    fmt = str(story.get("format") or os.environ.get("FORMAT_IN") or "9:16")
    if fmt not in ("9:16", "16:9"):
        fmt = "9:16"
    return [s for s in (story.get("scenes") or []) if isinstance(s, dict)], fmt


def client_kwargs():
    """hf_token (gradio_client 1.x) vs token (2.x): pick what this build has."""
    import inspect
    from gradio_client import Client

    kwargs = {"verbose": False}
    params = inspect.signature(Client.__init__).parameters
    if HF_TOKEN:
        if "hf_token" in params:
            kwargs["hf_token"] = HF_TOKEN
        elif "token" in params:
            kwargs["token"] = HF_TOKEN
    return kwargs


def make_client(space):
    import importlib.metadata as meta
    from gradio_client import Client

    kwargs = client_kwargs()
    auth = "hf_token" if "hf_token" in kwargs else ("token" if "token" in kwargs else "anonymous")
    try:
        version = meta.version("gradio_client")
    except Exception:
        version = "?"
    print("HF_CLIENT gradio_client=%s auth=%s space=%s" % (version, auth, space), flush=True)
    try:
        return Client(space, **kwargs)
    except TypeError:
        # Unknown kwarg in this gradio_client version: stay anonymous.
        return Client(space, verbose=False)


def make_image(client, prompt, width, height, dest, index=0):
    """One FLUX call with retries; a moderated prompt falls back to safe art."""
    current = prompt
    for attempt in range(1, 4):
        try:
            result = client.predict(
                current, 42 + attempt, True, width, height, 4,
                api_name="/infer",
            )
            path = result[0] if isinstance(result, (list, tuple)) else result
            path = str(path)
            if not os.path.isfile(path) or os.path.getsize(path) < 1024:
                raise RuntimeError("empty image result")
            shutil.copyfile(path, dest)
            return True
        except Exception as exc:
            detail = str(exc).replace("\n", " ")[:160]
            if is_quota(exc):
                QUOTA["hit"] = True
                warn("flux quota exhausted: %s" % detail[:120])
                return False
            warn("flux attempt %d failed: %s" % (attempt, detail))
            if is_blocked(exc) and current == prompt:
                current = SAFE_PROMPTS[index % len(SAFE_PROMPTS)]
                print("HF_PROMPT_FALLBACK scene=%d safe=true" % index, flush=True)
                continue
            time.sleep(3 * attempt)
    return False


def make_i2v(image_path, prompt, width, height, dest, seconds=3.5):
    """LTX image-to-video. Returns True only when ffprobe likes the clip."""
    from gradio_client import Client, handle_file

    # LTX wants multiples of 32 capped at 1280 per side (768x1344 is rejected).
    w, h = int(width), int(height)
    scale = min(1.0, 1280.0 / max(w, h))
    w = max(256, int(w * scale) // 32 * 32)
    h = max(256, int(h * scale) // 32 * 32)
    try:
        client = make_client(LTX_SPACE)
        result = client.predict(
            prompt, NEGATIVE, handle_file(image_path), None,
            h, w, "image-to-video", float(seconds), 9,
            1234, True, 3.0, False,
            api_name="/image_to_video",
        )
    except Exception as exc:
        reason = str(exc).replace("\n", " ")[:160]
        if is_quota(exc):
            QUOTA["hit"] = True
            warn("i2v quota exhausted: %s" % reason[:120])
            return False, "quota"
        warn("i2v call failed: %s" % reason)
        return False, "call:%s" % reason

    if isinstance(result, dict):
        path = result.get("video") or result.get("path") or result.get("name") or ""
    elif isinstance(result, (list, tuple)):
        path = result[0] if result else ""
    else:
        path = result
    path = str(path)
    if not path or not os.path.isfile(path):
        warn("i2v returned no file: %s" % repr(result)[:120])
        return False, "no_file"
    size = os.path.getsize(path)
    if not ffprobe_video_ok(path):
        warn("i2v output failed ffprobe size=%d file=%s" % (size, os.path.basename(path)))
        return False, "invalid_output:size=%d" % size
    shutil.copyfile(path, dest)
    if not ffprobe_video_ok(dest):
        return False, "invalid_copy"
    return True, "ok"


def main():
    scenes, fmt = load_scenes()
    if not scenes:
        log("HF_VISUALS_SKIP reason=no_scenes")
        return 0
    if not HF_TOKEN:
        log("HF_VISUALS_SKIP reason=no_token")
        return 0

    os.makedirs(OUT_DIR, exist_ok=True)
    sizes = SIZES.get(fmt, SIZES["9:16"])

    try:
        client = make_client(FLUX_SPACE)
    except Exception as exc:
        log("HF_VISUALS_SKIP reason=flux_init %s" % str(exc).replace("\n", " ")[:140])
        return 0

    manifest = {"format": fmt, "images": [], "clips": []}
    images = 0
    clips = 0
    hero_budget = 2

    # Pass 1: stills. They are the backbone of the reel, so they get the quota
    # first; a hero clip must never starve a scene of its artwork.
    stills = []
    story_dir = os.path.dirname(os.path.abspath(STORYBOARD))
    for index, scene in enumerate(scenes):
        prompt = str(scene.get("visual_prompt") or "").strip()
        if not prompt:
            continue
        png = os.path.join(OUT_DIR, "hf_scene_%d.png" % index)
        if scene_has_valid_media(scene, story_dir):
            log("HF_SCENE_SKIP scene=%d reason=media" % index)
            continue
        if existing_still_ok(png):
            images += 1
            manifest["images"].append({"scene": index, "file": png,
                                       "kept": True, "prompt": prompt[:200]})
            log("HF_IMAGE_KEEP scene=%d bytes=%d" % (index, os.path.getsize(png)))
            continue
        width, height = sizes[0] if index % 2 == 0 else sizes[1]
        full_prompt = "%s. %s" % (prompt, STYLE)

        if not make_image(client, full_prompt, width, height, png, index):
            log("HF_IMAGE_FAIL scene=%d" % index)
            continue
        images += 1
        manifest["images"].append({"scene": index, "file": png,
                                   "size": "%dx%d" % (width, height),
                                   "prompt": prompt[:200]})
        log("HF_FLUX_IMAGE scene=%d %dx%d bytes=%d" % (index, width, height,
                                                       os.path.getsize(png)))
        stills.append((index, scene, full_prompt, width, height, png))

    # Pass 2: optional image-to-video on hero scenes, cheapest-first (largest
    # quota left goes to the first hero shot).
    if os.environ.get("HF_I2V", "1") != "0":
        for index, scene, full_prompt, width, height, png in stills:
            if not bool(scene.get("hero")) or hero_budget <= 0 or QUOTA["hit"]:
                continue
            hero_budget -= 1
            mp4 = os.path.join(OUT_DIR, "hf_scene_%d.mp4" % index)
            ok, reason = make_i2v(png, full_prompt, width, height, mp4)
            if ok:
                clips += 1
                manifest["clips"].append({"scene": index, "file": mp4})
                log("HF_I2V_CLIP scene=%d bytes=%d" % (index, os.path.getsize(mp4)))
            else:
                log("HF_I2V_SKIP scene=%d reason=%s" % (index, reason))

    with open(os.path.join(OUT_DIR, "hf_manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=1)

    if QUOTA["hit"]:
        log("HF_QUOTA_EXHAUSTED free ZeroGPU quota spent; visuals degraded softly")
    log("HF_FLUX_IMAGES=%d" % images)
    log("HF_I2V_CLIPS=%d" % clips)
    log("HF_VISUALS_DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
