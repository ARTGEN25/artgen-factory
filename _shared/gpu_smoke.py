"""GPU smoke test: Hugging Face ZeroGPU + Kaggle real GPU.

Prints one marker per capability so the workflow log is machine-readable:
  HF_AUTH, HF_ZEROGPU, KAGGLE_AUTH, KAGGLE_PUSH, KAGGLE_STATUS, KAGGLE_GPU

Design notes (learned the hard way):
- Kaggle must be told the accelerator explicitly. `enable_gpu: true` alone can
  keep a previously CPU-pinned kernel on CPU, so we set `machine_shape` in the
  metadata and pass `--accelerator NvidiaTeslaT4` on push.
- A fresh kernel slug per run avoids stale machine shapes entirely.
- The smoke waits 4 minutes: free T4 can queue longer, so a TIMEOUT is a
  queue signal, not a config failure (auth/push are reported separately).
- `gpu_ok.txt` existing is not proof of a GPU. We require CUDA=True and a real
  device name; CUDA=False is a hard failure.
"""

import json
import os
import re
import subprocess
import sys
import time
import urllib.request

HF_TOKEN = os.environ.get("HF_TOKEN", "")
KG_USER = os.environ.get("KAGGLE_USERNAME", "")
KG_KEY = os.environ.get("KAGGLE_KEY", "")

ACCEL = "NvidiaTeslaT4"  # T4 x2 on Kaggle
RUN_TAG = re.sub(r"[^0-9A-Za-z-]", "", os.environ.get("RUN_ID", "")) or str(int(time.time()))
SLUG = ("artgen-gpu-smoke-" + RUN_TAG)[:50]

KDIR = "/tmp/kg_smoke"
OUTDIR = "/tmp/kg_out"
TS = 15  # seconds between status polls
WAIT_SECONDS = 240  # 4 minutes: smoke test must stay quick
CALL_TIMEOUT = 45  # hard cap per kaggle CLI call
QUERY_KERNEL = os.environ.get("QUERY_KERNEL", "").strip()

# Code that runs inside the Kaggle GPU kernel. Kept as a constant so it can be
# compile-checked without pushing.
KERNEL_CODE = "\n".join([
    "import shutil, subprocess",
    "info = []",
    "try:",
    "    import torch",
    "    avail = bool(torch.cuda.is_available())",
    "    dev = torch.cuda.get_device_name(0) if avail else 'NONE'",
    "    info.append('CUDA=%s DEV=%s' % (avail, dev))",
    "except Exception as e:",
    "    info.append('TORCH_ERR=' + str(e))",
    "nsmi = shutil.which('nvidia-smi') or '/usr/bin/nvidia-smi'",
    "try:",
    "    out = subprocess.check_output([nsmi, '--query-gpu=name,memory.total', '--format=csv,noheader']).decode().strip()",
    "    info.append('SMI=' + out.replace(chr(10), '; '))",
    "except Exception as e:",
    "    info.append('SMI_ERR=' + str(e))",
    "res = ' | '.join(info)",
    "print('KAGGLE_PROBE:', res)",
    "with open('gpu_ok.txt', 'w') as f:",
    "    f.write(res + chr(10))",
]) + "\n"


def sh(cmd, timeout=CALL_TIMEOUT, **kw):
    """run() with a hard timeout; a hung Kaggle call must not stall the job."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
    except subprocess.TimeoutExpired:
        class _Timeout:
            returncode = 124
            stdout = ""
            stderr = "command timed out after %ss" % timeout
        return _Timeout()


# ---------------------------------------------------------------------------
# Hugging Face: token auth + one ZeroGPU image generation.
# ---------------------------------------------------------------------------
def hf_check():
    if not HF_TOKEN:
        print("HF_AUTH=FAIL token missing")
        return
    req = urllib.request.Request(
        "https://huggingface.co/api/whoami-v2",
        headers={"Authorization": "Bearer " + HF_TOKEN},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode())
        print("HF_AUTH=OK type=" + str(data.get("type", "user")))
    except Exception as exc:
        print("HF_AUTH=FAIL " + str(exc)[:100])
        raise SystemExit(1)

    try:
        from gradio_client import Client

        client = Client("black-forest-labs/FLUX.1-schnell", token=HF_TOKEN)
        res = client.predict(
            prompt="a tiny glowing blue cube floating in dark space, 3d render",
            api_name="/infer",
        )
        path = res[0] if isinstance(res, (list, tuple)) else res
        size = os.path.getsize(path) if path and os.path.exists(str(path)) else 0
        if size > 0:
            print("HF_ZEROGPU=OK bytes=%d" % size)
        else:
            print("HF_ZEROGPU=WARN empty output")
    except Exception as exc:
        # ZeroGPU quota is shared and flaky; auth already passed, so warn only.
        print("HF_ZEROGPU=WARN " + str(exc).replace("\n", " ")[:120])


# ---------------------------------------------------------------------------
# Kaggle: auth, push a GPU kernel, wait, then verify the real device.
# ---------------------------------------------------------------------------
def kaggle_setup():
    kdir = os.path.expanduser("~/.kaggle")
    os.makedirs(kdir, exist_ok=True)
    path = os.path.join(kdir, "kaggle.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"username": KG_USER, "key": KG_KEY}, fh)
    os.chmod(path, 0o600)


def kaggle_auth():
    p = sh(["kaggle", "kernels", "list", "-m", "--page-size", "1"])
    if p.returncode != 0:
        # Older CLIs do not know --page-size; retry plain.
        p = sh(["kaggle", "kernels", "list", "-m"])
    if p.returncode != 0:
        print("KAGGLE_AUTH=FAIL " + (p.stderr or p.stdout).replace("\n", " ")[:140])
        raise SystemExit(1)
    print("KAGGLE_AUTH=OK")


def kaggle_quota():
    p = sh(["kaggle", "quota"], timeout=45)
    if p.returncode == 0:
        for line in p.stdout.splitlines()[:5]:
            if line.strip():
                print("KAGGLE_QUOTA=" + line.strip()[:180])
    else:
        print("KAGGLE_QUOTA=UNAVAILABLE")


def kaggle_push():
    os.makedirs(KDIR, exist_ok=True)
    os.makedirs(OUTDIR, exist_ok=True)
    slug = (KG_USER + "/" + SLUG)[:60]
    meta = {
        "id": slug,
        "title": SLUG,
        "code_file": "smoke.py",
        "language": "python",
        "kernel_type": "script",
        "is_private": True,
        "enable_gpu": True,
        "enable_tpu": False,
        "enable_internet": True,
        "machine_shape": ACCEL,
        "dataset_sources": [],
        "competition_sources": [],
        "kernel_sources": [],
    }
    with open(os.path.join(KDIR, "kernel-metadata.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2)

    with open(os.path.join(KDIR, "smoke.py"), "w", encoding="utf-8") as fh:
        fh.write(KERNEL_CODE)

    cleanup_stale(slug)

    p = sh(["kaggle", "kernels", "push", "-p", KDIR, "--accelerator", ACCEL])
    if p.returncode != 0:
        text = (p.stderr or p.stdout).lower()
        if "no such option" in text or "unrecognized" in text:
            # Very old CLI: metadata machine_shape is still set above.
            p = sh(["kaggle", "kernels", "push", "-p", KDIR])
    if p.returncode != 0:
        print("KAGGLE_PUSH=FAIL " + (p.stderr or p.stdout).replace("\n", " ")[:160])
        raise SystemExit(1)
    print("KAGGLE_PUSH=OK")
    print("KAGGLE_KERNEL=" + slug)
    print("KAGGLE_MACHINE=" + ACCEL)
    return slug


def kaggle_wait(slug):
    state = "TIMEOUT"
    last = ""
    deadline = time.time() + WAIT_SECONDS
    next_beat = 0.0
    while time.time() < deadline:
        p = sh(["kaggle", "kernels", "status", slug])
        text = (p.stdout + " " + p.stderr)
        low = text.lower()
        last = text.strip().replace("\n", " ")[:300]
        if "complete" in low:
            state = "COMPLETE"
            break
        if "error" in low or "cancel" in low:
            state = "ERROR"
            break
        if time.time() >= next_beat:
            print("KAGGLE_WAIT=%ds %s" % (int(WAIT_SECONDS - (deadline - time.time())), last))
            next_beat = time.time() + 60
        time.sleep(TS)
    print("KAGGLE_STATUS=" + state)
    if state != "COMPLETE":
        print("KAGGLE_RAW_STATUS=" + last)
    return state


def kaggle_fetch(slug):
    for attempt in range(3):
        p = sh(["kaggle", "kernels", "output", slug, "-p", OUTDIR])
        if p.returncode == 0:
            break
        print("KAGGLE_OUTPUT_RETRY=%d %s" % (attempt + 1, (p.stderr or "").replace("\n", " ")[:120]))
        time.sleep(5)


def kaggle_diag(slug):
    # The status call already carried the failure message; also try the log.
    p = sh(["kaggle", "kernels", "logs", slug], timeout=60)
    out = (p.stdout or "") + (p.stderr or "")
    lines = [ln for ln in out.splitlines() if ln.strip()]
    for ln in lines[-8:]:
        print("KAGGLE_KERNEL_LOG=" + ln[:220])
    kaggle_fetch(slug)
    for name in sorted(os.listdir(OUTDIR)) if os.path.isdir(OUTDIR) else []:
        if name.endswith((".log", ".txt")):
            try:
                with open(os.path.join(OUTDIR, name), "r", encoding="utf-8", errors="replace") as fh:
                    tail = [ln for ln in fh.read().splitlines() if ln.strip()][-6:]
                if tail:
                    print("KAGGLE_FILE=" + name + ": " + " | ".join(tail)[:240])
            except Exception:
                pass


def cleanup_stale(current_id):
    """Delete leftover QUEUED artgen kernels so they cannot hold a GPU slot.

    A kernel stuck in QUEUED for hours blocks every later push on the account,
    which is exactly what made the smoke look broken. Running work is untouched.
    """
    import csv
    import io

    p = sh(["kaggle", "kernels", "list", "-m", "--page-size", "50", "-v"], timeout=60)
    if p.returncode != 0:
        return
    for row in csv.DictReader(io.StringIO(p.stdout)):
        ref = str(row.get("ref") or row.get("Ref") or "")
        status = " ".join(str(v) for k, v in row.items() if k and "status" in k.lower())
        if not ref or ref == current_id or "artgen" not in ref:
            continue
        if "queued" not in status.lower():
            continue
        d = sh(["kaggle", "kernels", "delete", ref, "--yes"], timeout=45)
        if d.returncode == 0:
            print("KAGGLE_STALE_DELETED=" + ref.split("/")[-1][:46])


def gpu_probe_ok(flat):
    """True only when the kernel actually saw CUDA and a named device."""
    cuda = re.search(r"CUDA=True\b", flat) is not None
    dev = re.search(r"DEV=(?!NONE\b)([^|]+)", flat)
    return cuda and bool(dev)


def kaggle_verify(slug):
    kaggle_fetch(slug)
    path = os.path.join(OUTDIR, "gpu_ok.txt")
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        print("KAGGLE_GPU=FAIL no gpu_ok.txt")
        raise SystemExit(1)

    probe = open(path, "r", encoding="utf-8", errors="replace").read().strip()
    flat = probe.replace("\n", " ")
    print("KAGGLE_PROBE=" + flat[:240])

    if not gpu_probe_ok(flat):
        print("KAGGLE_GPU=FAIL gpu_ok.txt proved no usable GPU: " + flat[:200])
        raise SystemExit(1)

    print("KAGGLE_GPU=OK device=" + flat[:220])


def main():
    if QUERY_KERNEL:
        # Read-only probe of an existing kernel (no new queue entry).
        slug = QUERY_KERNEL if "/" in QUERY_KERNEL else KG_USER + "/" + QUERY_KERNEL
        print("GPU_SMOKE query kernel=%s" % slug)
        kaggle_setup()
        kaggle_auth()
        state = kaggle_wait(slug)
        if state != "COMPLETE":
            kaggle_diag(slug)
            raise SystemExit(1)
        kaggle_verify(slug)
        print("GPU_SMOKE=DONE")
        return

    print("GPU_SMOKE start kernel=%s accel=%s" % (SLUG, ACCEL))
    hf_check()
    kaggle_setup()
    kaggle_auth()
    kaggle_quota()
    slug = kaggle_push()
    state = kaggle_wait(slug)
    if state != "COMPLETE":
        kaggle_diag(slug)
        # Leave nothing QUEUED behind: that is what stalled later runs.
        sh(["kaggle", "kernels", "delete", slug, "--yes"], timeout=45)
        raise SystemExit(1)
    kaggle_verify(slug)
    if sh(["kaggle", "kernels", "delete", slug, "--yes"], timeout=45).returncode == 0:
        print("KAGGLE_SMOKE_CLEANED=" + slug.split("/")[-1][:46])
    print("GPU_SMOKE=DONE")


if __name__ == "__main__":
    main()
