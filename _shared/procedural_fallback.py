#!/usr/bin/env python3
"""_shared/procedural_fallback.py - animated starfield when every AI route dies.

Last resort only: when Hugging Face returns no usable still and the Kaggle T4
kernel is unavailable, the reel still deserves motion. This renders a real
animated clip (drifting starfield, rotating nebula gradient, diagonal light
sweeps, pulsing orbit rings) with numpy + Pillow, then encodes it with ffmpeg.

It is intentionally small: no models, no network, ~200 frames at half output
resolution, upscaled by ffmpeg. Anything missing (numpy, Pillow, ffmpeg) prints
PROCEDURAL_SKIP and exits 0 so the caller keeps its normal gradient path.

Output: public/assets/proc_fallback.mp4 (looped by video_assemble.py)
"""

import argparse
import math
import os
import shutil
import subprocess
import sys
import tempfile


def log(message):
    print(message, flush=True)


def skip(reason):
    log("PROCEDURAL_SKIP reason=%s" % reason)
    return 0


def _deps():
    try:
        import numpy as np
        from PIL import Image
        return np, Image
    except Exception:
        return None, None


def render_frames(np, Image, directory, width, height, frames, fps=30):
    """Write frame_%04d.png files. Returns the number written."""
    rng = np.random.default_rng(7)

    # --- static layers -----------------------------------------------------
    yy = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None]
    xx = np.linspace(0.0, 1.0, width, dtype=np.float32)[None, :]

    # Deep navy -> indigo -> teal vertical palette.
    base_top = np.array([0.020, 0.030, 0.075], dtype=np.float32)
    base_mid = np.array([0.060, 0.035, 0.140], dtype=np.float32)
    base_low = np.array([0.010, 0.055, 0.110], dtype=np.float32)
    blend_mid = np.clip(yy / 0.55, 0.0, 1.0)
    blend_low = np.clip((yy - 0.55) / 0.45, 0.0, 1.0)
    background = (
        base_top * (1.0 - blend_mid)[..., None]
        + base_mid * blend_mid[..., None]
    )
    background = background * (1.0 - blend_low)[..., None] + base_low * blend_low[..., None]
    # yy is (h, 1): broadcast the gradient across the full width once here.
    background = (background + 0.0 * xx[..., None]).astype(np.float32)

    # Soft centre glow (the "planet" the camera drifts around).
    cx, cy = 0.52, 0.44
    radial = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
    glow = np.exp(-(radial / 0.34) ** 2).astype(np.float32)
    glow_color = np.array([0.16, 0.24, 0.46], dtype=np.float32)

    # Vignette.
    vignette = np.clip(1.0 - 1.35 * np.sqrt((xx - 0.5) ** 2 + (yy - 0.5) ** 2), 0.15, 1.0)

    # Star field with parallax depth.
    count = int(width * height / 1500)
    star_x = rng.uniform(0.0, 1.0, count).astype(np.float32)
    star_y = rng.uniform(0.0, 1.0, count).astype(np.float32)
    star_depth = rng.uniform(0.25, 1.0, count).astype(np.float32)
    star_phase = rng.uniform(0.0, 2.0 * math.pi, count).astype(np.float32)
    star_speed = rng.uniform(0.25, 1.0, count).astype(np.float32)
    star_tint = rng.uniform(0.72, 1.0, count).astype(np.float32)

    xs = np.arange(width)
    ys = np.arange(height)

    for index in range(frames):
        t = index / float(fps)

        # Moving nebula: cheap phase shift of the vertical gradient.
        drift = 0.035 * math.sin(t * 0.9)
        frame = background.copy()
        frame += glow[..., None] * glow_color * (0.75 + 0.25 * math.sin(t * 1.3))

        # Two diagonal light sweeps travelling across the frame.
        for order, (speed, phase, tint) in enumerate((
                (0.28, 0.0, np.array([0.22, 0.34, 0.62], dtype=np.float32)),
                (-0.19, 2.1, np.array([0.38, 0.20, 0.55], dtype=np.float32)))):
            pos = (t * speed + phase) % 1.6 - 0.3
            band = np.exp(-(((xx * 0.8 + yy * 0.6) - pos) / 0.10) ** 2)
            frame += band[..., None] * tint * 0.55

        # Pulsing orbit rings around the glow centre.
        ring = np.sin(radial * 46.0 - t * 2.4) * np.exp(-(radial / 0.42) ** 2)
        frame += ring[..., None] * np.array([0.10, 0.22, 0.34], dtype=np.float32) * 0.6

        # Stars: parallax upward drift + twinkle, splatted with 1/2 px radius.
        sx = (star_x + 0.012 * np.sin(t * 0.6 + star_phase)) % 1.0
        sy = (star_y - star_depth * 0.018 * t) % 1.0
        bright = (0.45 + 0.55 * (0.5 + 0.5 * np.sin(star_phase + t * star_speed * 2.2))) * star_tint
        px = np.clip((sx * (width - 1)).astype(np.int32), 0, width - 1)
        py = np.clip((sy * (height - 1)).astype(np.int32), 0, height - 1)
        np.add.at(frame, (py, px), (bright * 0.9)[:, None])
        np.add.at(frame, (py, np.clip(px + 1, 0, width - 1)), (bright * 0.35)[:, None])
        np.add.at(frame, (np.clip(py + 1, 0, height - 1), px), (bright * 0.25)[:, None])

        frame *= vignette[..., None]
        np.clip(frame, 0.0, 1.0, out=frame)
        image = Image.fromarray((frame * 255.0).astype(np.uint8), mode="RGB")
        image.save(os.path.join(directory, "frame_%04d.png" % index))

    return frames


def encode(directory, out_path, width, height, fps=30):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False, "ffmpeg_missing"
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-framerate", str(fps), "-i", os.path.join(directory, "frame_%04d.png"),
        "-vf", "scale=%d:%d:flags=lanczos,format=yuv420p" % (width, height),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", out_path,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0 or not os.path.isfile(out_path):
        tail = " | ".join((proc.stderr or "").strip().splitlines()[-2:])[:200]
        return False, "ffmpeg_failed:%s" % tail
    if os.path.getsize(out_path) < 8192:
        return False, "too_small"
    return True, "bytes=%d" % os.path.getsize(out_path)


def main(argv):
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="public/assets/proc_fallback.mp4")
    parser.add_argument("--format", default=os.environ.get("FORMAT_IN", "9:16"))
    parser.add_argument("--seconds", type=float, default=7.0)
    parser.add_argument("--fps", type=int, default=30)
    args = parser.parse_args(argv[1:])

    np, Image = _deps()
    if np is None:
        return skip("numpy_or_pillow_missing")
    if not shutil.which("ffmpeg"):
        return skip("ffmpeg_missing")

    portrait = args.format != "16:9"
    width, height = (540, 960) if portrait else (960, 540)
    frames = max(120, int(args.seconds * args.fps))

    out_path = args.out
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="proc_fallback_")
    try:
        written = render_frames(np, Image, tmp, width, height, frames, args.fps)
        if written < 60:
            return skip("too_few_frames")
        ok, detail = encode(tmp, out_path, 1080, 1920 if portrait else 1080, args.fps)
        if not ok:
            return skip(detail)
        log("PROCEDURAL_OK frames=%d seconds=%.1f path=%s %s"
            % (written, written / float(args.fps), out_path, detail))
        return 0
    except Exception as exc:  # noqa: BLE001 - fallback must never break a build
        return skip("render_failed:%s" % str(exc).replace("\n", " ")[:120])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
