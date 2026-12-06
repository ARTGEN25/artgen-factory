#!/usr/bin/env python3
"""_shared/stock_media.py - optional free stock B-roll for VIDEO_STUDIO.

For every storyboard scene with a `broll_query` (and no `media.src` already
supplied by a Drive raw folder) this fetches one matching HD clip from Pexels
or Pixabay, validates it with ffprobe and wires `scene.media`.

The script is strictly best-effort: no key, a rate limit, an oversized file or
a bad probe only skips that scene. The rich motion-graphics layout stays intact
and the build never fails because stock footage was unavailable.

Env (either is enough, both optional):
    PEXELS_API_KEY
    PIXABAY_API_KEY

Usage:
    python3 stock_media.py --storyboard public/storyboard.json --out-dir public
    python3 stock_media.py --format 16:9 --limit 1
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

UA = "ARTGEN-stock-media/1.0 (+https://github.com/ARTGEN25/artgen-factory)"
MIN_BYTES = 48 * 1024
DEFAULT_MAX_MB = 15


def note(message):
    print(message, file=sys.stderr)


def skip(scene_index, reason):
    note("STOCK_SKIP scene=%d reason=%s" % (scene_index, reason))


def http_json(url, headers=None, timeout=30):
    request = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def remote_size(url):
    request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            value = response.headers.get("Content-Length")
            return int(value) if value and value.isdigit() else None
    except Exception:
        return None


def download(url, dest, max_bytes):
    request = urllib.request.Request(url, headers={"User-Agent": UA})
    written = 0
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest) or ".", prefix="stock.", suffix=".part")
    try:
        with urllib.request.urlopen(request, timeout=60) as response, os.fdopen(fd, "wb") as fh:
            while True:
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise ValueError("over %d bytes" % max_bytes)
                fh.write(chunk)
        if written < MIN_BYTES:
            raise ValueError("suspiciously small")
        os.replace(tmp, dest)
        return written
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def probe(path):
    """Return (width, height, duration) or None when the file is unusable."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", path],
            capture_output=True, text=True, timeout=60,
        )
        data = json.loads(result.stdout or "{}")
    except Exception:
        return None
    streams = data.get("streams") or []
    video = [item for item in streams if item.get("codec_type") == "video"]
    if not video:
        return None
    width = int(video[0].get("width") or 0)
    height = int(video[0].get("height") or 0)
    duration = 0.0
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except Exception:
        duration = 0.0
    if duration <= 0:
        try:
            duration = float(video[0].get("duration") or 0)
        except Exception:
            duration = 0.0
    if width < 360 or height < 360 or duration <= 1.0:
        return None
    return width, height, duration


def rank(candidates, portrait):
    """Prefer portrait HD, then a width close to 1080, then smaller files."""

    def score(item):
        width = int(item.get("width") or 0)
        height = int(item.get("height") or 0)
        vertical = height > width
        distance = abs(width - 1080)
        size = item.get("size")
        return (
            0 if (portrait and vertical) else 1,
            0 if 720 <= width <= 1920 else 1,
            distance,
            size if isinstance(size, int) and size > 0 else 0,
        )

    return sorted(candidates, key=score)


def pexels_candidates(query, portrait):
    key = os.environ.get("PEXELS_API_KEY", "").strip()
    if not key:
        return []
    params = {
        "query": query,
        "per_page": "8",
        "size": "medium",
        "orientation": "portrait" if portrait else "landscape",
    }
    url = "https://api.pexels.com/videos/search?" + urllib.parse.urlencode(params)
    data = http_json(url, {"Authorization": key})
    found = []
    for video in data.get("videos") or []:
        if not isinstance(video, dict):
            continue
        for item in video.get("video_files") or []:
            if not isinstance(item, dict):
                continue
            link = str(item.get("link") or "")
            if not link.startswith("https://") or not link.lower().endswith(".mp4"):
                continue
            if str(item.get("file_type") or "video/mp4") != "video/mp4":
                continue
            found.append({
                "provider": "pexels",
                "url": link,
                "width": int(item.get("width") or 0),
                "height": int(item.get("height") or 0),
                "size": None,
            })
    return found


def pixabay_candidates(query, portrait):
    key = os.environ.get("PIXABAY_API_KEY", "").strip()
    if not key:
        return []
    params = {
        "key": key,
        "q": query,
        "per_page": "10",
        "video_type": "film",
        "safesearch": "true",
        "orientation": "vertical" if portrait else "horizontal",
    }
    url = "https://pixabay.com/api/videos/?" + urllib.parse.urlencode(params)
    data = http_json(url)
    found = []
    for hit in data.get("hits") or []:
        if not isinstance(hit, dict):
            continue
        videos = hit.get("videos")
        if not isinstance(videos, dict):
            continue
        for name in ("large", "medium", "small"):
            item = videos.get(name)
            if not isinstance(item, dict):
                continue
            link = str(item.get("url") or "")
            if not link.startswith("https://") or not link.lower().endswith(".mp4"):
                continue
            found.append({
                "provider": "pixabay",
                "url": link,
                "width": int(item.get("width") or 0),
                "height": int(item.get("height") or 0),
                "size": int(item.get("size") or 0) or None,
            })
    return found


def slugify(text, fallback):
    value = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return (value or fallback)[:28].strip("-") or fallback


def fetch_scene(scene, scene_index, out_dir, portrait, max_bytes):
    query = " ".join(str(scene.get("broll_query") or "").split())
    if not query:
        return None

    candidates = []
    errors = []
    for provider in (pexels_candidates, pixabay_candidates):
        try:
            candidates.extend(provider(query, portrait))
        except urllib.error.HTTPError as exc:
            errors.append("%s_http_%s" % (provider.__name__.split("_")[0], exc.code))
        except Exception as exc:
            errors.append("%s_%s" % (provider.__name__.split("_")[0], type(exc).__name__))
    if not candidates:
        skip(scene_index, "no_results" + ((":" + ",".join(errors)) if errors else ""))
        return None

    assets = os.path.join(out_dir, "assets")
    os.makedirs(assets, exist_ok=True)
    base = "stock_%02d_%s" % (scene_index + 1, slugify(query, "clip"))

    for candidate in rank(candidates, portrait):
        url = candidate["url"]
        size = candidate.get("size")
        if isinstance(size, int) and size > max_bytes:
            continue
        head = remote_size(url)
        if head is not None and head > max_bytes:
            continue

        name = base + ".mp4"
        dest = os.path.join(assets, name)
        counter = 1
        while os.path.exists(dest):
            counter += 1
            name = "%s_%d.mp4" % (base, counter)
            dest = os.path.join(assets, name)

        try:
            written = download(url, dest, max_bytes)
        except Exception as exc:
            errors.append("%s_download_%s" % (candidate["provider"], type(exc).__name__))
            continue

        info = probe(dest)
        if info is None:
            errors.append("%s_probe_failed" % candidate["provider"])
            try:
                os.remove(dest)
            except OSError:
                pass
            continue

        width, height, duration = info
        note("STOCK_OK scene=%d provider=%s file=assets/%s bytes=%d duration=%.2fs res=%dx%d" % (
            scene_index + 1, candidate["provider"], name, written, duration, width, height))
        return {"type": "video", "src": "assets/" + name}

    skip(scene_index, "all_candidates_failed" + ((":" + ",".join(errors[-3:])) if errors else ""))
    return None


def main():
    parser = argparse.ArgumentParser(description="Optional stock B-roll for storyboard scenes")
    parser.add_argument("--storyboard", default="public/storyboard.json")
    parser.add_argument("--out-dir", default="public")
    parser.add_argument("--format", default="9:16")
    parser.add_argument("--limit", type=int, default=2, help="max scenes to fetch (default 2)")
    parser.add_argument("--max-mb", type=int, default=DEFAULT_MAX_MB)
    args = parser.parse_args()

    path = args.storyboard
    if not os.path.isfile(path):
        note("STOCK_SKIP reason=no_storyboard")
        return 0

    try:
        with open(path, "r", encoding="utf-8") as fh:
            story = json.load(fh)
    except Exception:
        note("STOCK_SKIP reason=invalid_storyboard")
        return 0

    if not isinstance(story, dict) or not isinstance(story.get("scenes"), list):
        note("STOCK_SKIP reason=invalid_storyboard")
        return 0

    if not (os.environ.get("PEXELS_API_KEY", "").strip()
            or os.environ.get("PIXABAY_API_KEY", "").strip()):
        note("STOCK_SKIP reason=no_api_key")
        return 0

    portrait = str(args.format or "9:16") != "16:9"
    max_bytes = max(1, args.max_mb) * 1024 * 1024
    fetched = 0
    changed = False

    for index, scene in enumerate(story["scenes"]):
        if fetched >= max(0, args.limit):
            break
        if not isinstance(scene, dict):
            continue
        if not str(scene.get("broll_query") or "").strip():
            continue
        media = scene.get("media")
        if isinstance(media, dict) and str(media.get("src") or "").strip():
            skip(index, "existing_media")
            continue

        result = fetch_scene(scene, index, args.out_dir, portrait, max_bytes)
        if result:
            scene["media"] = result
            fetched += 1
            changed = True

    if changed:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(story, fh, ensure_ascii=False, indent=1)
            fh.write("\n")
        os.replace(tmp, path)

    note("STOCK_DONE fetched=%d" % fetched)
    return 0


if __name__ == "__main__":
    sys.exit(main())
