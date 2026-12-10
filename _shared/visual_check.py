#!/usr/bin/env python3
"""_shared/visual_check.py - reject black, white and HTML-corrupt media.

The visual pipeline downloads assets from three very different places (Hugging
Face ZeroGPU, a Kaggle T4 kernel, Drive). Any of them can hand back a solid
black PNG when a model fails, an HTML error page renamed to .png, or a 0-byte
video. This module is the single gate: nothing reaches the timeline unless it
carries real pixel variance.

Rules
  image  exists, > 5 KB, >= 300x300, RGB mean > 5.0, stddev > 8.0
  video  ffprobe video stream, duration > 0.8 s, midpoint frame stddev > 6.0

CLI (all lines are machine-readable and safe to grep)
  python3 visual_check.py image PATH
  python3 visual_check.py video PATH
  python3 visual_check.py sweep --kind image --dir public/assets --prefix hf_scene_
  python3 visual_check.py sweep --kind video --dir public/assets

A rejected file is deleted during a sweep, so it can never enter the render.
Exit code is always 0 in sweep mode (best effort); single-file mode returns 1
on a reject so a shell caller can branch on it.
"""

import argparse
import glob
import json
import math
import os
import subprocess
import sys
import tempfile

MIN_IMAGE_BYTES = 5120          # below this it is a stub, not artwork
MIN_SIDE = 300
MIN_STDDEV = 8.0                # solid black / solid white both fail this
MIN_MEAN = 5.0                  # pure black (mean 0) fails here too
MIN_VIDEO_SECONDS = 0.8
MIN_VIDEO_STDDEV = 6.0
MIN_VIDEO_BYTES = 4096

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp")
VIDEO_EXTS = (".mp4", ".mov", ".m4v", ".webm", ".mkv")


def _pil():
    try:
        from PIL import Image, ImageStat  # noqa: F401
        return Image, ImageStat
    except Exception:
        return None, None


def _stats(path):
    """Return (width, height, mean, stddev) for an image, or raise ValueError."""
    Image, ImageStat = _pil()
    if Image is None:
        raise ValueError("pillow_missing")
    try:
        with Image.open(path) as img:
            img.load()
            width, height = img.size
            rgb = img.convert("RGB")
            stat = ImageStat.Stat(rgb)
            mean = sum(stat.mean) / 3.0
            # RMS across channels keeps one noisy channel from hiding two flat
            # ones (a mostly-black frame with a tiny red dot must still fail).
            variance = sum(value * value for value in stat.stddev) / 3.0
            stddev = math.sqrt(variance)
    except Exception as exc:  # noqa: BLE001 - any decode error is a reject
        raise ValueError("unreadable:%s" % str(exc).replace("\n", " ")[:90])
    return width, height, float(mean), float(stddev)


def check_image(path):
    """Return (ok, reason). Never raises."""
    if not os.path.isfile(path):
        return False, "missing"
    try:
        size = os.path.getsize(path)
    except OSError:
        return False, "unreadable"
    if size < MIN_IMAGE_BYTES:
        return False, "too_small:%dB" % size
    try:
        width, height, mean, stddev = _stats(path)
    except ValueError as exc:
        return False, str(exc)
    if width < MIN_SIDE or height < MIN_SIDE:
        return False, "too_narrow:%dx%d" % (width, height)
    if mean <= MIN_MEAN:
        return False, "too_dark:mean=%.1f" % mean
    if stddev <= MIN_STDDEV:
        return False, "flat:stddev=%.1f" % stddev
    return True, "w=%d h=%d mean=%.1f std=%.1f" % (width, height, mean, stddev)


def _ffprobe(path):
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", path],
            capture_output=True, text=True, timeout=60,
        )
        return json.loads(proc.stdout or "{}")
    except Exception:
        return {}


def check_video(path):
    """Return (ok, reason). Never raises."""
    if not os.path.isfile(path):
        return False, "missing"
    try:
        size = os.path.getsize(path)
    except OSError:
        return False, "unreadable"
    if size < MIN_VIDEO_BYTES:
        return False, "too_small:%dB" % size

    probe = _ffprobe(path)
    streams = probe.get("streams") or []
    video = [s for s in streams if s.get("codec_type") == "video"]
    if not video:
        return False, "no_video_stream"
    try:
        duration = float((probe.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        try:
            duration = float(video[0].get("duration") or 0)
        except (TypeError, ValueError):
            duration = 0.0
    if duration <= MIN_VIDEO_SECONDS:
        return False, "too_short:%.2fs" % duration

    # Midpoint frame, so a black intro/outro cannot mask a valid body.
    frame = None
    try:
        fd, frame = tempfile.mkstemp(prefix="vc_frame_", suffix=".png")
        os.close(fd)
        at = max(0.1, duration / 2.0)
        proc = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", "%.3f" % at, "-i", path,
             "-frames:v", "1", "-y", frame],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0 or not os.path.isfile(frame) or os.path.getsize(frame) < 1024:
            return False, "frame_extract_failed"
        width, height, mean, stddev = _stats(frame)
    except ValueError as exc:
        return False, "frame_%s" % exc
    except Exception as exc:  # noqa: BLE001
        return False, "frame_error:%s" % str(exc)[:80]
    finally:
        if frame:
            try:
                os.remove(frame)
            except OSError:
                pass

    if mean <= MIN_MEAN:
        return False, "too_dark:mean=%.1f" % mean
    if stddev <= MIN_VIDEO_STDDEV:
        return False, "flat:stddev=%.1f" % stddev
    return True, "dur=%.2fs w=%d h=%d std=%.1f" % (duration, width, height, stddev)


def validate_image(path):
    ok, detail = check_image(path)
    print("VISUAL_CHECK=%s kind=image file=%s %s"
          % ("OK" if ok else "REJECT", os.path.basename(path),
             detail if ok else "reason=%s" % detail))
    return ok


def validate_video(path):
    ok, detail = check_video(path)
    print("VISUAL_CHECK=%s kind=video file=%s %s"
          % ("OK" if ok else "REJECT", os.path.basename(path),
             detail if ok else "reason=%s" % detail))
    return ok


def _candidates(directory, kind, prefix):
    exts = IMAGE_EXTS if kind == "image" else VIDEO_EXTS
    found = []
    for ext in exts:
        found.extend(glob.glob(os.path.join(directory, "%s*%s" % (prefix, ext))))
    return sorted(set(os.path.abspath(path) for path in found))


def sweep(directory, kind, prefix="", remove=True):
    """Validate every matching asset, deleting rejects. Returns (ok, rejected)."""
    if not os.path.isdir(directory):
        print("VISUAL_CHECK=SKIP kind=%s dir_missing=%s" % (kind, directory))
        return 0, 0
    checker = validate_image if kind == "image" else validate_video
    ok = rejected = 0
    for path in _candidates(directory, kind, prefix):
        if checker(path):
            ok += 1
            continue
        rejected += 1
        if remove:
            try:
                os.remove(path)
                print("VISUAL_REMOVED file=%s" % os.path.basename(path))
            except OSError as exc:
                print("VISUAL_REMOVE_FAIL file=%s error=%s"
                      % (os.path.basename(path), str(exc)[:80]))
    print("VISUAL_CHECK_SWEEP kind=%s dir=%s prefix=%s ok=%d rejected=%d"
          % (kind, directory, prefix or "*", ok, rejected))
    return ok, rejected


def main(argv):
    parser = argparse.ArgumentParser(add_help=True)
    sub = parser.add_subparsers(dest="cmd")

    one = sub.add_parser("image")
    one.add_argument("path")

    vid = sub.add_parser("video")
    vid.add_argument("path")

    scan = sub.add_parser("sweep")
    scan.add_argument("--kind", choices=("image", "video"), default="image")
    scan.add_argument("--dir", default="public/assets")
    scan.add_argument("--prefix", default="")
    scan.add_argument("--keep", action="store_true",
                      help="report rejects but do not delete them")
    scan.add_argument("--strict", action="store_true",
                      help="exit 1 when anything was rejected")

    stats = sub.add_parser("stats")
    stats.add_argument("path")

    args = parser.parse_args(argv[1:])
    if args.cmd == "image":
        return 0 if validate_image(args.path) else 1
    if args.cmd == "video":
        return 0 if validate_video(args.path) else 1
    if args.cmd == "sweep":
        _ok, rejected = sweep(args.dir, args.kind, args.prefix,
                              remove=not args.keep)
        return 1 if (args.strict and rejected) else 0
    if args.cmd == "stats":
        try:
            width, height, mean, stddev = _stats(args.path)
            print("STATS w=%d h=%d mean=%.2f stddev=%.2f"
                  % (width, height, mean, stddev))
            return 0
        except ValueError as exc:
            print("STATS_FAIL reason=%s" % exc)
            return 1
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
