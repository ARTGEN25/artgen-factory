#!/usr/bin/env python3
"""_shared/kaggle_3d.py - optional Tesla T4 Blender Cycles booster.

Looks for one `blender_3d` scene in public/storyboard.json and renders a real
illuminated 3D animation (glowing spheres, orbit rings, particle halo, orbiting
camera) with Blender 4.2 + Cycles/CUDA on a Kaggle T4. The clip is a bonus: it
is polled for at most 240 s, and every failure path prints KAGGLE_3D_SKIP with
a reason and exits 0, so HF/fallback visuals always carry the reel.

Output: public/assets/kaggle_3d.mp4 (+ KAGGLE_3D=OK marker)
"""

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

import kaggle_cli as kc

try:
    import kaggle_session as ks
except Exception:  # noqa: BLE001 - interactive fallback is optional
    ks = None

STORYBOARD = os.environ.get("KAGGLE_STORYBOARD", "public/storyboard.json")
ASSETS = os.environ.get("KAGGLE_OUT_DIR", "public/assets")
KG_USER = os.environ.get("KAGGLE_USERNAME", "").strip()
KG_KEY = os.environ.get("KAGGLE_KEY", "").strip()

ACCEL = "NvidiaTeslaT4"
GPU_MODE = "enable_gpu"  # flagless push: default T4 x2 (no machine_shape)
RUN_WAIT = 720              # once RUNNING, Blender installs + renders 72 frames
CALL_TIMEOUT = 45           # one hung CLI call may not eat the whole budget
POLL_SECONDS = 15


def _env_int(name, default, minimum=1):
    raw = str(os.environ.get(name) or "").strip()
    if raw.isdigit() and int(raw) >= minimum:
        return int(raw)
    return default


# Bounded batch probe: explicit-T4 batch kernels have stayed QUEUED for hours.
# Probe only ~45s, then delete the queued kernel and run in an interactive T4.
BATCH_PROBE_SEC = _env_int(
    "KAGGLE_3D_BATCH_PROBE_SEC",
    _env_int("KAGGLE_3D_QUEUE_WAIT", 45))
QUEUE_WAIT = BATCH_PROBE_SEC

THEMES = ("solar_planets", "neutron_star", "3d_orbit", "3d_stat_towers",
          "3d_galaxy", "3d_monolith")
KEYWORDS = ("solar", "planet", "orbit", "neutron", "star", "galaxy", "space",
            "3d spheres", "3d spheres", "tower", "monolith")

RUN_TAG = re.sub(r"[^0-9A-Za-z-]", "", os.environ.get("RUN_ID", "")) or str(int(time.time()))
SLUG = ("artgen-3d-" + RUN_TAG)[:50]

KDIR = "/tmp/kg_3d"
OUTDIR = "/tmp/kg_3d_out"


def log(msg):
    print(msg, flush=True)


def skip(reason):
    log("KAGGLE_3D_SKIP reason=%s" % reason)
    return 0


def sh(cmd, timeout=CALL_TIMEOUT):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        class _T:
            returncode = 124
            stdout = ""
            stderr = "timeout after %ss" % timeout
        return _T()


def ffprobe_ok(path):
    if not os.path.isfile(path) or os.path.getsize(path) < 4096:
        return False
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", path],
            capture_output=True, text=True, timeout=60,
        )
        data = json.loads(out.stdout or "{}")
    except Exception:
        return False
    streams = data.get("streams") or []
    video = [s for s in streams if s.get("codec_type") == "video"]
    duration = float((data.get("format") or {}).get("duration") or 0)
    return bool(video) and duration > 1.0


# ---------------------------------------------------------------------------
# Storyboard: which scene wants a real 3D render, and in which aspect?
# ---------------------------------------------------------------------------
def pick_scene():
    try:
        with open(STORYBOARD, "r", encoding="utf-8") as fh:
            story = json.load(fh)
    except Exception as exc:
        return None, "9:16", "storyboard_unreadable:%s" % str(exc)[:60]

    fmt = str(story.get("format") or os.environ.get("FORMAT_IN") or "9:16")
    if fmt not in ("9:16", "16:9"):
        fmt = "9:16"

    scenes = story.get("scenes") or []
    for index, scene in enumerate(scenes):
        if not isinstance(scene, dict):
            continue
        flag = scene.get("blender_3d")
        theme = ""
        if isinstance(flag, str) and flag.strip().lower() not in ("", "false", "no", "0"):
            theme = flag.strip().lower()
        elif flag is True:
            theme = "auto"
        if theme:
            return index, fmt, theme

        blob = " ".join(str(scene.get(k) or "") for k in
                        ("visual_prompt", "visual", "text", "kicker", "subtext"))
        low = blob.lower()
        if any(word in low for word in KEYWORDS) or any(t in low for t in THEMES):
            return index, fmt, "auto"

    if story.get("blender_3d") is True:
        return 0, fmt, "auto"
    return None, fmt, "no_3d_scene"


# ---------------------------------------------------------------------------
# Kaggle kernel payload. Blender is installed inside the kernel; nothing here
# runs on the GitHub runner.
# ---------------------------------------------------------------------------
def kernel_script(theme, width, height, frames=72, workdir="/kaggle/working"):
    return r'''
import glob, json, os, re, subprocess, sys, tarfile, urllib.request

THEME = %(theme)r
WIDTH = %(width)d
HEIGHT = %(height)d
FRAMES = %(frames)d
FPS = 24
WORK = %(work)r
OUT = WORK + "/blender_3d.mp4"


def log(msg):
    print(msg, flush=True)


def run(cmd, **kw):
    return subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True,
                          text=True, timeout=kw.pop("timeout", 1800), **kw)


def latest_blender_url():
    index = "https://download.blender.org/release/Blender4.2/"
    try:
        html = urllib.request.urlopen(index, timeout=60).read().decode("utf-8", "replace")
        names = re.findall(r'blender-(4\.2\.[0-9]+)-linux-x64\.tar\.xz', html)
        if names:
            version = sorted(set(names), key=lambda v: [int(p) for p in v.split(".")])[-1]
            return index + "blender-%%s-linux-x64.tar.xz" %% version
    except Exception as exc:
        log("BLENDER_INDEX_WARN %%s" %% str(exc)[:120])
    return index + "blender-4.2.3-linux-x64.tar.xz"


def install_blender():
    url = latest_blender_url()
    log("BLENDER_URL " + url)
    archive = "/tmp/blender.tar.xz"
    try:
        urllib.request.urlretrieve(url, archive)
        with tarfile.open(archive) as tar:
            tar.extractall("/tmp/blender")
        for root, dirs, files in os.walk("/tmp/blender"):
            if "blender" in files and root.endswith("linux-x64"):
                os.chmod(os.path.join(root, "blender"), 0o755)
                return os.path.join(root, "blender")
    except Exception as exc:
        log("BLENDER_DOWNLOAD_WARN %%s" %% str(exc)[:200])

    # Fallback: distro package.
    run("apt-get update -qq && apt-get install -y -qq blender")
    found = run("command -v blender").stdout.strip()
    return found or ""


BLENDER_SCRIPT = r"""import bpy, glob, math, random
from mathutils import Vector

W, H, FRAMES = %(width)d, %(height)d, %(frames)d
THEME = %(theme)r
FPS = %(fps)d
WORK = %(work)r

scene = bpy.context.scene
scene.render.engine = "CYCLES"
prefs = bpy.context.preferences.addons["cycles"].preferences
prefs.compute_device_type = "CUDA"
prefs.get_devices()
for dev in prefs.devices:
    dev.use = dev.type == "CUDA"
scene.cycles.device = "GPU"
scene.cycles.samples = 12
scene.cycles.use_denoising = True
scene.cycles.use_adaptive_sampling = True
scene.cycles.adaptive_threshold = 0.05
scene.cycles.max_bounces = 2
# Reuse the BVH between frames: the scene is static, only the camera moves.
scene.render.use_persistent_data = True
scene.render.resolution_x = W
scene.render.resolution_y = H
scene.render.resolution_percentage = 100
scene.render.fps = FPS
scene.frame_start = 1
scene.frame_end = FRAMES
scene.render.image_settings.file_format = "FFMPEG"
scene.render.ffmpeg.format = "MPEG4"
scene.render.ffmpeg.codec = "H264"
scene.render.ffmpeg.constant_rate_factor = "HIGH"
scene.render.filepath = WORK + "/blender_3d"

# Dark space world with a cool gradient feel.
world = bpy.data.worlds.new("Space")
scene.world = world
world.use_nodes = True
bg = world.node_tree.nodes["Background"]
bg.inputs[0].default_value = (0.01, 0.012, 0.035, 1.0)
bg.inputs[1].default_value = 0.35

def emission(name, color, strength):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nodes = mat.node_tree.nodes
    nodes.clear()
    out = nodes.new("ShaderNodeOutputMaterial")
    em = nodes.new("ShaderNodeEmission")
    em.inputs["Color"].default_value = (color[0], color[1], color[2], 1.0)
    em.inputs["Strength"].default_value = strength
    mat.node_tree.links.new(em.outputs["Emission"], out.inputs["Surface"])
    return mat

def sphere(loc, radius, mat):
    bpy.ops.mesh.primitive_uv_sphere_add(segments=48, ring_count=24,
                                         radius=radius, location=loc)
    obj = bpy.context.active_object
    obj.data.materials.append(mat)
    bpy.ops.object.shade_smooth()
    return obj

palette = {
    "solar_planets": [(0.10, 0.55, 1.00), (1.00, 0.42, 0.12), (0.55, 0.35, 1.00)],
    "neutron_star": [(0.75, 0.90, 1.00), (0.35, 0.60, 1.00), (1.00, 0.85, 0.55)],
    "3d_orbit": [(0.15, 0.85, 0.95), (0.65, 0.35, 1.00), (0.95, 0.55, 0.20)],
    "3d_stat_towers": [(0.20, 0.95, 0.85), (0.95, 0.35, 0.55), (0.45, 0.55, 1.00)],
}.get(THEME, [(0.20, 0.85, 1.00), (0.70, 0.40, 1.00), (1.00, 0.55, 0.25)])

core = sphere((0, 0, 0.15), 1.05, emission("core", palette[0], 4.5))

# Orbit rings: thin tori around the core.
for i, radius in enumerate((2.0, 2.9, 3.8)):
    bpy.ops.mesh.primitive_torus_add(major_radius=radius, minor_radius=0.025,
                                     location=(0, 0, 0.1),
                                     rotation=(math.radians(74 + i * 12), 0, 0))
    bpy.context.active_object.data.materials.append(
        emission("ring%%d" %% i, palette[(i + 1) %% 3], 2.2))

# Planets on the rings.
for i, radius in enumerate((2.0, 2.9, 3.8)):
    angle = i * 2.1
    size = 0.22 + 0.1 * i
    sphere((radius * math.cos(angle), radius * math.sin(angle), 0.1 + 0.25 * i),
           size, emission("planet%%d" %% i, palette[i %% 3], 3.0))

# Particle halo.
random.seed(7)
for i in range(220):
    phi = random.uniform(0, math.tau)
    theta = math.acos(random.uniform(-0.85, 0.85))
    r = random.uniform(3.2, 6.4)
    sphere((r * math.sin(theta) * math.cos(phi),
            r * math.sin(theta) * math.sin(phi),
            r * math.cos(theta) * 0.7),
           random.uniform(0.01, 0.035),
           emission("dust%%d" %% i, palette[i %% 3], random.uniform(1.0, 2.6)))

# Key + rim light so the glow reads as 3D, not flat sprites.
for loc, energy, color in (
    ((5.0, -4.0, 4.0), 900, (0.45, 0.65, 1.0)),
    ((-5.0, 3.5, 2.0), 500, (1.0, 0.45, 0.75)),
):
    light = bpy.data.lights.new("area", "AREA")
    light.energy = energy
    light.size = 6.0
    light.color = color
    obj = bpy.data.objects.new("area", light)
    obj.location = loc
    bpy.context.collection.objects.link(obj)

# Camera on an orbiting rig, always looking at the core.
rig = bpy.data.objects.new("rig", None)
bpy.context.collection.objects.link(rig)

cam_data = bpy.data.cameras.new("cam")
cam_data.lens = 40
cam = bpy.data.objects.new("cam", cam_data)
bpy.context.collection.objects.link(cam)
cam.parent = rig
cam.location = (0.0, -7.4, 1.55)
target = bpy.data.objects.new("target", None)
target.location = (0, 0, 0.25)
bpy.context.collection.objects.link(target)
track = cam.constraints.new("TRACK_TO")
track.target = target
track.track_axis = "TRACK_NEGATIVE_Z"
track.up_axis = "UP_Y"
scene.camera = cam

rig.rotation_euler = (0, 0, 0)
rig.keyframe_insert("rotation_euler", frame=1)
rig.rotation_euler = (0, 0, math.radians(34))
rig.keyframe_insert("rotation_euler", frame=FRAMES)

# Slow breathing zoom on the camera itself.
cam.keyframe_insert("location", frame=1)
cam.location = (0.0, -6.6, 1.75)
cam.keyframe_insert("location", frame=FRAMES)

for fobj in (rig, cam):
    for fc in fobj.animation_data.action.fcurves:
        for kp in fc.keyframe_points:
            kp.interpolation = "BEZIER"

print("RENDER_START frames=%%d samples=%%d" %% (FRAMES, scene.cycles.samples), flush=True)
bpy.ops.render.render(animation=True)
print("RENDER_DONE", flush=True)
"""


def main():
    blender = install_blender()
    if not blender:
        log("BLENDER_INSTALL_FAIL")
        sys.exit(1)
    log("BLENDER_BIN " + blender)

    os.makedirs(WORK, exist_ok=True)
    script_path = WORK + "/render_3d.py"
    with open(script_path, "w") as fh:
        fh.write(BLENDER_SCRIPT)

    env = dict(os.environ, PYTHONHASHSEED="0")
    proc = run([blender, "-b", "--python", script_path], timeout=2400, env=env)
    tail = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()][-12:]
    for line in tail:
        log("BLENDER_LOG " + line[:200])
    if proc.returncode != 0:
        for line in (proc.stderr or "").splitlines()[-8:]:
            log("BLENDER_ERR " + line[:200])

    # Blender names movie output "<filepath><start>-<end>.mp4", so the frame
    # range in the name changes whenever we tune the shot: glob, never hardcode.
    made = sorted(glob.glob(WORK + "/blender_3d*.mp4"))
    for candidate in made:
        if os.path.getsize(candidate) > 4096:
            log("KAGGLE_3D_RENDERED bytes=%%d file=%%s"
                %% (os.path.getsize(candidate), os.path.basename(candidate)))
            return 0
    log("KAGGLE_3D_RENDER_FAIL files=%%s" %% repr(sorted(os.listdir(WORK))[:12]))
    sys.exit(1)

main()
''' % {"theme": theme, "width": width, "height": height, "frames": frames,
       "fps": 24, "work": workdir}


def write_kernel(theme, width, height):
    os.makedirs(KDIR, exist_ok=True)
    os.makedirs(OUTDIR, exist_ok=True)
    slug = (KG_USER + "/" + SLUG)[:60]
    meta = {
        "id": slug,
        "title": SLUG,
        "code_file": "render.py",
        "language": "python",
        "kernel_type": "script",
        "is_private": True,
        "enable_gpu": "true",
        "enable_tpu": "false",
        "enable_internet": "true",
        "dataset_sources": [],
        "competition_sources": [],
        "kernel_sources": [],
    }
    with open(os.path.join(KDIR, "kernel-metadata.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2)
    with open(os.path.join(KDIR, "render.py"), "w", encoding="utf-8") as fh:
        fh.write(kernel_script(theme, width, height))
    return slug


def kernel_rows():
    """Recent own kernels as [{ref, last_run}] (empty when the CLI cannot answer)."""
    return kc.list_my_kernels(limit=40, timeout=60)


def cleanup_stale(current_slug):
    """Delete leftover QUEUED artgen kernels.

    Kaggle keeps a stuck kernel in QUEUED for hours and every later push then
    waits behind it, so a dead smoke/3d kernel from an earlier run can block the
    whole account. `kernels list -v` has no status column in 1.x or 2.x, so each
    candidate is probed with `kernels status`; only QUEUED siblings are removed
    and running work is untouched.
    """
    removed = 0
    for ref in kc.queued_stale_refs(current_slug, marker="artgen", max_probe=6):
        if kc.delete_kernel(ref, timeout=45):
            removed += 1
            name = ref.split("/")[-1]
            log("KAGGLE_3D_STALE_DELETED %s" % name[:46])
    return removed


CLI_NOISE = kc.CLI_NOISE_MARKERS


def cli_noise(line):
    return kc.is_noise(line)


def kernel_log_tail(slug, lines=10):
    """Last real kernel log lines; tells us where a render got stuck or died.

    `kaggle kernels logs` only exists in CLI 2.x; on 1.x the helper returns ''
    instead of letting the CLI's "invalid choice: 'logs'" error reach the log.
    """
    text = kc.kernel_logs(slug, timeout=90)
    if not text:
        return ""
    joined = " | ".join(text.splitlines()[-lines:])
    return joined[:900]


def recent_states(limit=6, max_probe=4):
    """Best-effort view of our recent kernels; explains long QUEUED waits.

    The list CSV carries ref + lastRunTime only, so status comes from one
    `kernels status` probe per candidate (bounded to max_probe).
    """
    rows, queued = [], 0
    try:
        for item in kc.list_my_kernels(limit=limit, timeout=60):
            ref = item["ref"]
            if "artgen" not in ref:
                continue
            short = ref.split("/")[-1]
            status = "?"
            if len(rows) < max_probe:
                state, _detail = kc.kernel_status(ref, timeout=25)
                status = state
            if status == "QUEUED":
                queued += 1
            stamp = item.get("last_run", "")
            rows.append("%s[%s%s]" % (short[:38], status[:18],
                                      (" " + stamp) if stamp else ""))
        return "queued=%d %s" % (queued, " ".join(rows))[:400]
    except Exception as exc:
        return "parse_warn=%s" % str(exc)[:80]


def kaggle_setup():
    kdir = os.path.expanduser("~/.kaggle")
    os.makedirs(kdir, exist_ok=True)
    path = os.path.join(kdir, "kaggle.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"username": KG_USER, "key": KG_KEY}, fh)
    os.chmod(path, 0o600)


def wait_for(slug, queue_wait=None, run_wait=None, clock=time.time,
             sleep=time.sleep):
    """Bounded wait (default 45s QUEUED probe) with injectable clock for tests."""
    qwait = BATCH_PROBE_SEC if queue_wait is None else int(queue_wait)
    rwait = RUN_WAIT if run_wait is None else int(run_wait)
    return kc.wait_for(slug, queue_wait=qwait, run_wait=rwait,
                       poll=POLL_SECONDS, timeout=CALL_TIMEOUT,
                       clock=clock, sleep=sleep)


def _session_slug():
    suffix = "-s"
    budget = max(1, 60 - len(KG_USER) - 1)
    base = SLUG[:max(1, budget - len(suffix))]
    return KG_USER + "/" + (base + suffix)[:budget]


def _interactive_render(theme, width, height, started):
    """Run the Blender kernel in an interactive T4 session after queue timeout."""
    if ks is None:
        log("KAGGLE_3D_INTERACTIVE_SKIP reason=session_module_missing")
        return ""
    workdir = "/tmp/artgen_3d_sess"
    code = kernel_script(theme, width, height, workdir=workdir)
    try:
        code += ks.emit_artifact_footer(workdir, ("blender_3d*.mp4",))
    except Exception:
        pass
    ok, output = ks.run_interactive(
        code, _session_slug(), label="KAGGLE_3D_SESSION")
    if not ok:
        log("KAGGLE_3D_INTERACTIVE_FAIL reason=exec_or_session")
        return ""
    try:
        files = ks.parse_artifacts(output)
        shutil.rmtree(OUTDIR, ignore_errors=True)
        os.makedirs(OUTDIR, exist_ok=True)
        written = ks.write_artifacts(files, OUTDIR)
    except Exception as exc:  # noqa: BLE001
        log("KAGGLE_3D_INTERACTIVE_PARSE_WARN %s" % str(exc)[:100])
        return ""
    log("KAGGLE_3D_INTERACTIVE_FILES count=%d" % len(written))
    for path in written:
        name = os.path.basename(path)
        if name.endswith(".mp4") and "blender" in name:
            return path
    return ""


def main():
    index, fmt, theme = pick_scene()
    if index is None:
        return skip(theme)
    if not KG_USER or not KG_KEY:
        return skip("no_kaggle_creds")

    existing = os.path.join(ASSETS, "kaggle_3d.mp4")
    if ffprobe_ok(existing):
        log("KAGGLE_3D=OK reused=1 bytes=%d" % os.path.getsize(existing))
        return 0

    width, height = (720, 1280) if fmt == "9:16" else (1280, 720)
    log("KAGGLE_3D scene=%d format=%s theme=%s size=%dx%d accel=%s"
        % (index, fmt, theme, width, height, GPU_MODE))

    kaggle_setup()
    slug = write_kernel(theme, width, height)
    try:
        cleanup_stale(slug)
    except Exception as exc:  # noqa: BLE001 - cleanup is best effort
        log("KAGGLE_3D_CLEANUP_WARN %s" % str(exc)[:100])

    started = time.time()
    push = kc.run(["kernels", "push", "-p", KDIR], timeout=120)
    text = kc.strip_noise(push.text)
    low = text.lower()
    rejected = ("maximum batch" in low or "kernel push error" in low)
    if push.returncode != 0 or rejected:
        err = kc.mask(text)
        lines = [line.strip() for line in err.splitlines() if line.strip()]
        detail = " | ".join(lines[-3:])[:220]
        if "authentication required" in err.lower() or "kaggle_api_token" in err.lower():
            return skip("kaggle_auth_unavailable:%s" % detail[:140])
        return skip("push_failed:%s" % detail)

    state, last = wait_for(slug)
    last = (last or "")[:260]
    log("KAGGLE_3D_STATE %s waited=%ds" % (state, int(time.time() - started)))

    if state == "TIMEOUT_QUEUE":
        log("KAGGLE_3D_BATCH=QUEUED waited=%ds" % BATCH_PROBE_SEC)
        if kc.delete_kernel(slug, timeout=45):
            log("KAGGLE_3D_BATCH_CLEANED %s" % slug.split("/")[-1][:46])
        dest = _interactive_render(theme, width, height, started)
        if dest and ffprobe_ok(dest):
            os.makedirs(ASSETS, exist_ok=True)
            target = os.path.join(ASSETS, "kaggle_3d.mp4")
            shutil.copyfile(dest, target)
            log("KAGGLE_3D=OK scene=%d bytes=%d seconds=%.0f exec=interactive"
                % (index, os.path.getsize(target), time.time() - started))
            return 0
        return skip("interactive_no_output")

    if state != "COMPLETE":
        tail = kernel_log_tail(slug)
        if tail:
            log("KAGGLE_3D_LOGTAIL %s" % tail)
        queue_state = recent_states()
        if queue_state:
            log("KAGGLE_3D_QUEUE %s" % queue_state)
        if state in ("ERROR", "CANCEL"):
            files = kc.run(["kernels", "output", slug, "-p", OUTDIR], timeout=120)
            found = []
            for root, _dirs, names in os.walk(OUTDIR):
                for name in names:
                    found.append("%s(%d)" % (name, os.path.getsize(os.path.join(root, name))))
            if found:
                log("KAGGLE_3D_OUTPUT_FILES %s" % " ".join(found[:6])[:200])
            if files.returncode != 0:
                log("KAGGLE_3D_OUTPUT_WARN rc=%d" % files.returncode)
        kc.delete_kernel(slug, timeout=45)
        return skip("%s:%s" % (state.lower(), last[:180]))

    dest = ""
    for attempt in range(3):
        fetch = kc.run(["kernels", "output", slug, "-p", OUTDIR], timeout=180)
        if fetch.returncode == 0:
            break
        time.sleep(5)

    for root, _dirs, files in os.walk(OUTDIR):
        for name in files:
            if name.endswith(".mp4") and "blender" in name:
                dest = os.path.join(root, name)

    if not dest or not ffprobe_ok(dest):
        return skip("invalid_output")

    os.makedirs(ASSETS, exist_ok=True)
    target = os.path.join(ASSETS, "kaggle_3d.mp4")
    shutil.copyfile(dest, target)

    # Done with this kernel: delete it now. Every leftover QUEUED kernel used to
    # hold the account's GPU slot and stall the next run for 40+ minutes.
    if kc.delete_kernel(slug, timeout=45):
        log("KAGGLE_3D_CLEANED %s" % slug.split("/")[-1][:46])
    log("KAGGLE_3D=OK scene=%d bytes=%d seconds=%.0f"
        % (index, os.path.getsize(target), time.time() - started))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - optional booster, never fatal
        import traceback

        traceback.print_exc()
        detail = str(exc).replace("\n", " ")[:160]
        print("KAGGLE_3D_SKIP reason=crash:%s" % detail)
        sys.exit(0)
