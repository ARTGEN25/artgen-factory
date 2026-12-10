#!/usr/bin/env python3
"""_shared/kaggle_visuals.py - one T4 kernel for SDXL-Turbo stills (+ Blender).

When Hugging Face ZeroGPU delivers fewer than two usable stills (quota hit,
moderation, queue), or when a scene asks for a real Blender shot, this module
fills the gap on a Kaggle Tesla T4.

One kernel, one GPU slot, one queue wait. Kaggle accounts have a single GPU
slot, so running an image kernel and a 3D kernel in parallel deadlocks both.
The kernel does, in order:

  1. SDXL-Turbo (fp16, upcast VAE - mandatory on T4 or the VAE emits NaNs and
     every frame is black), 4 steps, guidance 0.0, 576x1024 / 1024x576.
  2. Optionally, the existing Blender Cycles shot, only if time remains.

Every downloaded asset goes through _shared/visual_check.py; a black or
corrupt file is deleted before the assembler can see it. The kernel is deleted
afterwards so no leftover QUEUED job can hold the GPU slot.

Outputs
  public/assets/hf_scene_<i>.png   (only scenes that had no valid HF still)
  public/assets/kaggle_3d.mp4      (when Blender succeeded)
  /tmp/artgen_diag.json            gpu_route + counters (merged, never clobbered)
  /tmp/gpu_route_kaggle.txt        one word for video_build.sh

Verdict lines
  KAGGLE_VISUALS=OK images=N blender=0|1 route=KAGGLE_SDXL_TURBO[+BLENDER]
  KAGGLE_VISUALS_SKIP reason=...
"""

import base64
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

try:
    import visual_check as vc
except Exception:  # noqa: BLE001 - the gate is optional at import time
    vc = None

try:
    import kaggle_3d as k3
except Exception:  # noqa: BLE001 - Blender helper is optional
    k3 = None

try:
    import hf_visuals as hv
    STYLE = hv.STYLE
except Exception:  # noqa: BLE001
    STYLE = ("3D Pixar-style cinematic render, volumetric lighting, soft global "
             "illumination, glossy materials, shallow depth of field, ultra detailed, "
             "rich colors, dramatic rim light, 8k octane render")

ACCEL = "NvidiaTeslaT4"
QUEUE_WAIT = 240          # never block the reel on a free-T4 queue
RUN_WAIT = 900            # SDXL stills + a short Blender render
POLL_SECONDS = 15
CALL_TIMEOUT = 45
MAX_IMAGES = 4
BLENDER_FRAMES = 72
BLENDER_DEADLINE = 170    # only start Blender if the stills finished this fast

STORYBOARD = os.environ.get("KAGGLE_STORYBOARD", "public/storyboard.json")
ASSETS = os.environ.get("KAGGLE_OUT_DIR", "public/assets")
KG_USER = os.environ.get("KAGGLE_USERNAME", "").strip()
KG_KEY = os.environ.get("KAGGLE_KEY", "").strip()

RUN_TAG = re.sub(r"[^0-9A-Za-z-]", "", os.environ.get("RUN_ID", "")) or str(int(time.time()))
SLUG = ("artgen-vis-" + RUN_TAG)[:50]
KDIR = "/tmp/kg_vis"
OUTDIR = "/tmp/kg_vis_out"


def log(message):
    print(message, flush=True)


def skip(reason):
    log("KAGGLE_VISUALS_SKIP reason=%s" % reason)
    try:
        with open("/tmp/gpu_route_kaggle.txt", "w", encoding="utf-8") as fh:
            fh.write("NONE\n")
    except OSError:
        pass
    return 0


def sh(cmd, timeout=CALL_TIMEOUT):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        class _Timeout:
            returncode = 124
            stdout = ""
            stderr = "timeout after %ss" % timeout
        return _Timeout()


def load_story():
    try:
        with open(STORYBOARD, "r", encoding="utf-8") as fh:
            story = json.load(fh)
    except Exception:
        return {}, "9:16", []
    fmt = str(story.get("format") or os.environ.get("FORMAT_IN") or "9:16")
    if fmt not in ("9:16", "16:9"):
        fmt = "9:16"
    return story, fmt, [s for s in (story.get("scenes") or []) if isinstance(s, dict)]


def plan():
    """Return (format, [(scene_index, prompt)], blender or None)."""
    _story, fmt, scenes = load_story()
    missing = []
    for index, scene in enumerate(scenes):
        prompt = str(scene.get("visual_prompt") or "").strip()
        if not prompt:
            continue
        path = os.path.join(ASSETS, "hf_scene_%d.png" % index)
        if os.path.isfile(path) and (vc is None or vc.check_image(path)[0]):
            continue
        missing.append((index, prompt))
    missing = missing[:MAX_IMAGES]

    blender = None
    if k3 is not None:
        try:
            index, _fmt, theme = k3.pick_scene()
            if index is not None:
                blender = (index, theme)
        except Exception:
            blender = None
    return fmt, missing, blender


def blender_payload(theme, width, height):
    """Base64 of kaggle_3d's standalone Blender kernel (reused, not duplicated)."""
    if k3 is None:
        return ""
    try:
        source = k3.kernel_script(theme, width, height, frames=BLENDER_FRAMES)
        return base64.b64encode(source.encode("utf-8")).decode("ascii")
    except Exception as exc:  # noqa: BLE001
        log("KAGGLE_VISUALS_WARN blender_payload:%s" % str(exc)[:100])
        return ""


KERNEL_TEMPLATE = r'''
import base64, json, os, subprocess, sys, time, traceback

SPEC = json.loads(__SPEC_JSON__)
T0 = time.time()


def log(message):
    print(message, flush=True)


def have(module):
    try:
        __import__(module)
        return True
    except Exception:
        return False


def pip_install():
    required = [m for m in ("diffusers", "transformers", "accelerate", "safetensors")
                if not have(m)]
    if required:
        log("PIP_INSTALL " + " ".join(required))
        subprocess.run([sys.executable, "-m", "pip", "install", "-q"] + required,
                       check=False)


def gen_images():
    import torch
    from diffusers import AutoPipelineForText2Image

    kwargs = dict(torch_dtype=torch.float16, variant="fp16", use_safetensors=True)
    try:
        pipe = AutoPipelineForText2Image.from_pretrained(
            "stabilityai/sdxl-turbo", safety_checker=None, **kwargs)
    except Exception as exc:
        log("SDXL_LOAD_RETRY " + str(exc).replace("\n", " ")[:140])
        pipe = AutoPipelineForText2Image.from_pretrained(
            "stabilityai/sdxl-turbo", **kwargs)

    pipe.to("cuda")
    # Critical on Tesla T4: fp16 VAE overflows and yields pure-black output.
    pipe.upcast_vae()
    try:
        pipe.vae.to("cuda", dtype=torch.float32)
    except Exception:
        pass
    try:
        pipe.set_progress_bar_config(disable=True)
    except Exception:
        pass
    log("SDXL_READY t=%.0f" % (time.time() - T0))

    for item in SPEC.get("images", []):
        target = "/kaggle/working/hf_scene_%d.png" % int(item["i"])
        try:
            image = pipe(prompt=item["prompt"], num_inference_steps=4,
                         guidance_scale=0.0, width=int(item["w"]),
                         height=int(item["h"])).images[0]
            image.save(target)
            log("SDXL_IMAGE scene=%d bytes=%d t=%.0f"
                % (int(item["i"]), os.path.getsize(target), time.time() - T0))
        except Exception as exc:
            log("SDXL_IMAGE_FAIL scene=%d %s"
                % (int(item["i"]), str(exc).replace("\n", " ")[:120]))

    try:
        del pipe
        torch.cuda.empty_cache()
    except Exception:
        pass


def gen_blender():
    payload = SPEC.get("blender_b64") or ""
    if not payload:
        return
    if time.time() - T0 > float(SPEC.get("blender_deadline") or 170):
        log("BLENDER_SKIP reason=image_budget")
        return
    path = "/kaggle/working/blender_job.py"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(base64.b64decode(payload).decode("utf-8"))
    log("BLENDER_START t=%.0f" % (time.time() - T0))
    proc = subprocess.run([sys.executable, path], timeout=1500)
    log("BLENDER_EXIT rc=%d t=%.0f" % (proc.returncode, time.time() - T0))


def main():
    if SPEC.get("images"):
        pip_install()
        gen_images()
    gen_blender()
    log("KERNEL_DONE t=%.0f" % (time.time() - T0))


try:
    main()
except Exception:
    traceback.print_exc()
log("KERNEL_EXIT_OK")
sys.exit(0)

'''


def write_kernel(spec):
    os.makedirs(KDIR, exist_ok=True)
    os.makedirs(OUTDIR, exist_ok=True)
    slug = (KG_USER + "/" + SLUG)[:60]
    meta = {
        "id": slug,
        "title": SLUG,
        "code_file": "run.py",
        "language": "python",
        "kernel_type": "script",
        "is_private": True,
        "enable_gpu": "true",
        "enable_tpu": "false",
        "enable_internet": "true",
        "machine_shape": ACCEL,
        "dataset_sources": [],
        "competition_sources": [],
        "kernel_sources": [],
    }
    with open(os.path.join(KDIR, "kernel-metadata.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2)
    with open(os.path.join(KDIR, "run.py"), "w", encoding="utf-8") as fh:
        fh.write(KERNEL_TEMPLATE.replace("__SPEC_JSON__", repr(json.dumps(spec))))
    return slug


def push(slug):
    proc = sh(["kaggle", "kernels", "push", "-p", KDIR, "--accelerator", ACCEL], timeout=150)
    if proc.returncode != 0:
        text = ((proc.stderr or "") + (proc.stdout or "")).lower()
        if "no such option" in text or "unrecognized" in text or "unknown option" in text:
            proc = sh(["kaggle", "kernels", "push", "-p", KDIR], timeout=150)
    if proc.returncode == 0:
        return True, ""
    err = (proc.stderr or "") + "\n" + (proc.stdout or "")
    if KG_USER:
        err = err.replace(KG_USER, "***")
    lines = [line.strip() for line in err.splitlines() if line.strip()]
    return False, " | ".join(lines[-3:])[:220]


def wait_for(slug):
    started = time.time()
    state = "TIMEOUT"
    running_at = 0.0
    last = ""
    while True:
        probe = sh(["kaggle", "kernels", "status", slug])
        text = (probe.stdout or "") + " " + (probe.stderr or "")
        low = text.lower()
        kept = [line.strip() for line in text.splitlines()
                if line.strip() and "outdated" not in line.lower()]
        last = " ".join(kept)[:240]
        if KG_USER:
            last = last.replace(KG_USER + "/", "***/")
        now = time.time()
        if "complete" in low:
            state = "COMPLETE"
            break
        if "error" in low or "cancel" in low:
            state = "ERROR"
            break
        if "running" in low and not running_at:
            running_at = now
            log("KAGGLE_VISUALS_RUNNING after_queue=%ds" % int(now - started))
        if running_at:
            if now - running_at > RUN_WAIT:
                state = "TIMEOUT_RUN"
                break
        elif now - started > QUEUE_WAIT:
            state = "TIMEOUT_QUEUE"
            break
        time.sleep(POLL_SECONDS)
    return state, last


def download(slug):
    for _attempt in range(3):
        proc = sh(["kaggle", "kernels", "output", slug, "-p", OUTDIR], timeout=240)
        if proc.returncode == 0:
            return True
        time.sleep(5)
    return False


def harvest(fmt):
    """Validate downloaded outputs and install only the good ones."""
    images = 0
    blender_ok = False
    found_any = False
    for root, _dirs, names in os.walk(OUTDIR):
        for name in names:
            path = os.path.join(root, name)
            found_any = True
            if name.startswith("hf_scene_") and name.endswith(".png"):
                if vc is not None and not vc.validate_image(path):
                    continue
                if vc is None and os.path.getsize(path) < 5120:
                    continue
                os.makedirs(ASSETS, exist_ok=True)
                shutil.copyfile(path, os.path.join(ASSETS, name))
                images += 1
                continue
            if name.endswith(".mp4") and "blender" in name.lower():
                if vc is not None and not vc.validate_video(path):
                    continue
                os.makedirs(ASSETS, exist_ok=True)
                shutil.copyfile(path, os.path.join(ASSETS, "kaggle_3d.mp4"))
                blender_ok = True
    if not found_any:
        log("KAGGLE_VISUALS_WARN no_output_files")
    return images, blender_ok


def record_route(route, images, blender_ok):
    try:
        with open("/tmp/gpu_route_kaggle.txt", "w", encoding="utf-8") as fh:
            fh.write(route + "\n")
    except OSError:
        pass
    path = os.environ.get("ARTGEN_DIAG_PATH", "/tmp/artgen_diag.json")
    try:
        data = {}
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        if not isinstance(data, dict):
            data = {}
        data["gpu_route"] = route
        data["gpu_route_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        data["gpu_kaggle_images"] = int(images)
        data["gpu_kaggle_blender"] = 1 if blender_ok else 0
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - diagnostics never break the reel
        pass


def main():
    fmt, missing, blender = plan()
    if not missing and blender is None:
        return skip("nothing_to_do")
    if not KG_USER or not KG_KEY:
        return skip("no_kaggle_creds")

    width, height = (576, 1024) if fmt == "9:16" else (1024, 576)
    spec = {
        "images": [
            {"i": index, "prompt": "%s. %s" % (prompt, STYLE),
             "w": width, "h": height}
            for index, prompt in missing
        ],
        "blender_b64": "",
        "blender_deadline": BLENDER_DEADLINE,
    }
    if blender is not None:
        spec["blender_b64"] = blender_payload(blender[1], width, height)

    log("KAGGLE_VISUALS_PLAN images=%d blender=%s format=%s size=%dx%d accel=%s"
        % (len(missing), "yes" if blender else "no", fmt, width, height, ACCEL))

    try:
        k3.kaggle_setup()
    except Exception as exc:  # noqa: BLE001
        return skip("kaggle_setup:%s" % str(exc)[:100])

    slug = write_kernel(spec)
    if k3 is not None:
        try:
            removed = k3.cleanup_stale(slug)
            if removed:
                log("KAGGLE_VISUALS_STALE_DELETED %d" % removed)
        except Exception:  # noqa: BLE001
            pass

    ok, detail = push(slug)
    if not ok:
        if "authentication" in detail.lower() or "api token" in detail.lower():
            return skip("kaggle_auth:%s" % detail[:140])
        return skip("push_failed:%s" % detail)

    state, last = wait_for(slug)
    log("KAGGLE_VISUALS_STATE %s %s" % (state, last[:160]))

    got_outputs = download(slug)
    images = blender_ok = 0
    if got_outputs:
        images, blender_ok = harvest(fmt)
    else:
        log("KAGGLE_VISUALS_WARN output_download_failed")

    # Clean up immediately: a leftover kernel holds the account's only slot.
    if sh(["kaggle", "kernels", "delete", slug, "--yes"], timeout=60).returncode == 0:
        log("KAGGLE_3D_CLEANED %s" % slug.split("/")[-1][:46])

    route = "GONE"
    if images and blender_ok:
        route = "KAGGLE_SDXL_TURBO+BLENDER"
    elif images:
        route = "KAGGLE_SDXL_TURBO"
    elif blender_ok:
        route = "KAGGLE_BLENDER"

    record_route(route if images or blender_ok else "NONE", images, blender_ok)

    if not images and not blender_ok:
        log("KAGGLE_VISUALS_SKIP reason=no_valid_output state=%s" % state)
        return 0

    log("KAGGLE_VISUALS=OK images=%d blender=%d route=%s"
        % (images, 1 if blender_ok else 0, route))
    log("GPU_ROUTE=%s" % route)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - a visual booster is never fatal
        import traceback

        traceback.print_exc()
        print("KAGGLE_VISUALS_SKIP reason=crash:%s"
              % str(exc).replace("\n", " ")[:160])
        sys.exit(0)
