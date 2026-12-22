"""GPU smoke test: Hugging Face ZeroGPU + Kaggle real GPU.

Prints one marker per capability so the workflow log is machine-readable:
  HF_AUTH, HF_ZEROGPU, KAGGLE_AUTH, KAGGLE_PUSH, KAGGLE_STATUS, KAGGLE_GPU

Design notes (learned the hard way):
- `enable_gpu: true` alone gives the default GPU T4 x2 pool. Do NOT pass
  `--accelerator NvidiaTeslaT4` and do NOT set `machine_shape`: an explicit T4
  accelerator request sends batch kernels to a separate queue where they can
  stay KernelWorkerStatus.QUEUED for hours (AutoTuneNet#60: same probe pushed
  without the flag started in 20s on 2x Tesla T4).
- A fresh kernel slug per attempt avoids stale machine shapes and ghost queue
  entries. If a fresh flagless kernel is still QUEUED after 5 minutes, delete
  it and push a new slug (bounded retries), because a dead queue entry can
  also block later runs.
- A queue timeout is a capacity signal, not a config failure, but it used to
  hide the real cause: the CLI (kaggle 1.8.4, installed by a `kaggle<2` pin)
  printed a broken version warning into every status line and had no `logs`
  or `quota` subcommand. The workflow now pins kaggle 2.2.5 and all parsing
  goes through `kaggle_cli.py`, which strips that noise on any CLI version.
- `gpu_ok.txt` existing is not proof of a GPU. We require CUDA=True and a real
  device name; CUDA=False is a hard failure.
"""

import json
import os
import re
import shutil
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import kaggle_cli as kc  # noqa: E402

HF_TOKEN = os.environ.get("HF_TOKEN", "")
KG_USER = os.environ.get("KAGGLE_USERNAME", "")
KG_KEY = os.environ.get("KAGGLE_KEY", "")

GPU_MODE = "enable_gpu"  # default T4 x2 pool: no --accelerator / machine_shape
RUN_TAG = re.sub(r"[^0-9A-Za-z-]", "", os.environ.get("RUN_ID", "")) or str(int(time.time()))
SLUG = ("artgen-gpu-smoke-" + RUN_TAG)[:50]

KDIR = "/tmp/kg_smoke"
OUTDIR = "/tmp/kg_out"
TS = 15  # seconds between status polls
WAIT_SECONDS = 3600  # run budget once RUNNING (also overall ceiling)
STUCK_QUEUE_SEC = 300  # 5 min: default-pool GPU starts in seconds; queued = dead entry
MAX_REPUSH = 3  # bounded fresh-slug retries after deleting a dead queue entry
CALL_TIMEOUT = 45  # hard cap per kaggle CLI call
QUERY_KERNEL = os.environ.get("QUERY_KERNEL", "").strip()


def _env_int(name, default, minimum=1):
    raw = os.environ.get(name, "").strip()
    if raw.isdigit() and int(raw) >= minimum:
        return int(raw)
    return default


def _wait_budget():
    return _env_int("GPU_SMOKE_WAIT_SEC", WAIT_SECONDS, minimum=30)


def _stuck_queue_sec():
    return _env_int("GPU_SMOKE_STUCK_QUEUE_SEC", STUCK_QUEUE_SEC, minimum=1)


def _poll_seconds():
    return _env_int("GPU_SMOKE_POLL_SEC", TS, minimum=1)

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
    ver = kc.cli_version()
    print("KAGGLE_CLI=" + (ver or "unknown"))
    p = kc.run(["kernels", "list", "-m", "--page-size", "1"], timeout=CALL_TIMEOUT)
    if p.returncode != 0:
        p = kc.run(["kernels", "list", "-m"], timeout=CALL_TIMEOUT)
    if p.returncode != 0:
        detail = " ".join(kc.mask(kc.strip_noise(p.text)).split())[:160]
        print("KAGGLE_AUTH=FAIL " + detail)
        raise SystemExit(1)
    print("KAGGLE_AUTH=OK")


def kaggle_quota():
    rows = kc.quota_lines(timeout=CALL_TIMEOUT)
    if not rows:
        print("KAGGLE_QUOTA=UNAVAILABLE")
        return
    for row in rows[:4]:
        print("KAGGLE_QUOTA=" + row)


def _short_limit():
    return max(1, 60 - len(KG_USER) - 1)


def _slug_for(repush_attempt=0):
    """Unique kernel slug; retries use a new slug (not the dead queue entry)."""
    suffix = ("-r%d" % repush_attempt) if repush_attempt else ""
    max_short = _short_limit()
    base = SLUG[:max(1, max_short - len(suffix))]
    short = base + suffix
    return KG_USER + "/" + short[:max_short]


def _slug_with_tag(tag):
    suffix = "-" + re.sub(r"[^0-9A-Za-z-]", "", tag)[:10]
    max_short = _short_limit()
    base = SLUG[:max(1, max_short - len(suffix))]
    return KG_USER + "/" + (base + suffix)[:max_short]


def _notebook_json():
    lines = KERNEL_CODE.splitlines(True)
    return json.dumps({
        "cells": [{
            "cell_type": "code",
            "execution_count": None,
            "metadata": {},
            "outputs": [],
            "source": lines,
        }],
        "metadata": {
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python"},
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }, indent=1)


def _push_kernel(slug, repush_attempt=0, kernel_type="script", internet=True,
                 gpu=True):
    os.makedirs(KDIR, exist_ok=True)
    os.makedirs(OUTDIR, exist_ok=True)
    short = slug.split("/")[-1]
    code_file = "smoke.ipynb" if kernel_type == "notebook" else "smoke.py"
    meta = {
        "id": slug,
        "title": short,
        "code_file": code_file,
        "language": "python",
        "kernel_type": kernel_type,
        "is_private": True,
        "enable_gpu": bool(gpu),
        "enable_tpu": False,
        "enable_internet": bool(internet),
        # No machine_shape: explicit T4 requests are routed to a separate,
        # hours-long batch queue. `enable_gpu` alone gets default T4 x2.
        "dataset_sources": [],
        "competition_sources": [],
        "kernel_sources": [],
    }
    with open(os.path.join(KDIR, "kernel-metadata.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2)
    with open(os.path.join(KDIR, code_file), "w", encoding="utf-8") as fh:
        fh.write(_notebook_json() if kernel_type == "notebook" else KERNEL_CODE)

    cleanup_stale(slug)

    # Flagless push: `enable_gpu` in metadata selects default T4 x2.
    p = kc.run(["kernels", "push", "-p", KDIR], timeout=120)
    text = kc.strip_noise(p.text)
    low = text.lower()
    rejected = ("maximum batch" in low or "kernel push error" in low)
    if p.returncode != 0 or rejected:
        detail = " ".join(kc.mask(text).split())[:180]
        print("KAGGLE_PUSH=FAIL " + detail)
        return None
    if repush_attempt:
        print("KAGGLE_REPUSH=%d" % repush_attempt)
        print("KAGGLE_REPUSH_SLUG=" + short[:46])
    print("KAGGLE_PUSH=OK")
    print("KAGGLE_KERNEL=" + short[:46])
    print("KAGGLE_MACHINE=" + (GPU_MODE if gpu else "cpu"))
    print("KAGGLE_KERNEL_TYPE=" + kernel_type)
    return slug


def kaggle_push(repush_attempt=0):
    slug = _push_kernel(_slug_for(repush_attempt), repush_attempt=repush_attempt)
    if slug is None:
        raise SystemExit(1)
    return slug


def kaggle_wait(slug, queue_wait, run_wait):
    """Poll until terminal state or the per-attempt budget expires.

    Returns (state, last_detail) where state may be COMPLETE, ERROR, CANCEL,
    TIMEOUT_QUEUE, TIMEOUT_RUN or UNKNOWN.
    """
    def beat(elapsed, detail):
        print("KAGGLE_WAIT=%ds %s" % (elapsed, detail[:300]), flush=True)

    return kc.wait_for(
        slug, queue_wait=queue_wait, run_wait=run_wait,
        poll=_poll_seconds(), timeout=CALL_TIMEOUT, on_beat=beat,
    )


def _finish_wait(state, last, waited):
    if state.startswith("TIMEOUT"):
        print("KAGGLE_STATUS=TIMEOUT")
        print("KAGGLE_WAIT_CAUSE=" + state + " waited=%ds" % waited)
        print("KAGGLE_RAW_STATUS=" + last)
        return "TIMEOUT"
    print("KAGGLE_STATUS=" + state)
    if state != "COMPLETE":
        print("KAGGLE_RAW_STATUS=" + last)
    return state


def kaggle_fetch(slug):
    for attempt in range(3):
        p = kc.run(["kernels", "output", slug, "-p", OUTDIR], timeout=120)
        if p.returncode == 0:
            break
        print("KAGGLE_OUTPUT_RETRY=%d %s"
              % (attempt + 1, " ".join(kc.strip_noise(p.text).split())[:120]))
        time.sleep(5)


def kaggle_diag(slug):
    # 2.x has `kaggle kernels logs`; on 1.x it degrades to '' without noise.
    logs = kc.kernel_logs(slug, timeout=60)
    if logs:
        for ln in logs.splitlines()[-8:]:
            print("KAGGLE_KERNEL_LOG=" + ln[:220])
    else:
        print("KAGGLE_KERNEL_LOG=unavailable")
    kaggle_fetch(slug)
    for name in sorted(os.listdir(OUTDIR)) if os.path.isdir(OUTDIR) else []:
        if name.endswith((".log", ".txt")):
            try:
                with open(os.path.join(OUTDIR, name), "r", encoding="utf-8", errors="replace") as fh:
                    tail = [ln for ln in fh.read().splitlines()
                            if ln.strip() and not kc.is_noise(ln)][-6:]
                if tail:
                    print("KAGGLE_FILE=" + name + ": " + " | ".join(tail)[:240])
            except Exception:
                pass


def cleanup_stale(current_id):
    """Delete leftover QUEUED artgen kernels so they cannot hold a GPU slot.

    A kernel stuck in QUEUED blocks every later push on the account, which is
    exactly what made the smoke look broken. `kernels list -v` has no status
    column in either CLI generation, so each candidate is probed with
    `kernels status` first; RUNNING work is never touched.
    """
    rows = kc.list_my_kernels(limit=50)
    print("KAGGLE_OWNED=%d" % len(rows), flush=True)
    for ref in kc.queued_stale_refs(
            current_id, marker="artgen", max_probe=8,
            on_probe=lambda short, st: print(
                "KAGGLE_STALE_PROBE=%s:%s" % (short, st), flush=True)):
        if kc.delete_kernel(ref):
            print("KAGGLE_STALE_DELETED=" + ref.split("/")[-1][:46], flush=True)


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


def _reset_outdir():
    shutil.rmtree(OUTDIR, ignore_errors=True)
    os.makedirs(OUTDIR, exist_ok=True)


def _trick_wait(slug):
    state, last = kaggle_wait(slug, 120, 240)
    print("KAGGLE_TRICK_WAIT=%s:%s"
          % (slug.split("/")[-1][:40], state), flush=True)
    return state, last


def _try_gpu_trick(name, slug, kernel_type="script", internet=True):
    print("KAGGLE_TRICK_START=" + name, flush=True)
    _reset_outdir()
    pushed = _push_kernel(slug, kernel_type=kernel_type, internet=internet, gpu=True)
    if not pushed:
        print("KAGGLE_TRICK=%s:PUSH_FAIL" % name, flush=True)
        return False
    state, _last = _trick_wait(pushed)
    print("KAGGLE_TRICK=%s:%s" % (name, state), flush=True)
    if state == "COMPLETE":
        _reset_outdir()
        ok = True
        try:
            kaggle_verify(pushed)
        except SystemExit:
            ok = False
        if ok:
            print("KAGGLE_TRICK_WINNER=" + name, flush=True)
            if kc.delete_kernel(pushed, timeout=CALL_TIMEOUT):
                print("KAGGLE_TRICK_CLEANED=" + pushed.split("/")[-1][:46])
            return True
    else:
        kaggle_diag(pushed)
    if kc.delete_kernel(pushed, timeout=CALL_TIMEOUT):
        print("KAGGLE_TRICK_CLEANED=" + pushed.split("/")[-1][:46])
    return False


def run_matrix():
    """Test alternate scheduling tricks in one run (diagnostic; no HF check)."""
    print("GPU_SMOKE trick matrix")
    kaggle_setup()
    kaggle_auth()
    kaggle_quota()

    # 1. CPU probe: proves auth/push/scheduler works for non-GPU kernels.
    cpu_slug = _slug_with_tag("cpu")
    print("KAGGLE_TRICK_START=cpu", flush=True)
    pushed = _push_kernel(cpu_slug, kernel_type="script", internet=False, gpu=False)
    if pushed:
        state, _last = _trick_wait(pushed)
        print("KAGGLE_TRICK=cpu:%s" % state, flush=True)
        if kc.delete_kernel(pushed, timeout=CALL_TIMEOUT):
            print("KAGGLE_TRICK_CLEANED=" + pushed.split("/")[-1][:46])
    else:
        print("KAGGLE_TRICK=cpu:PUSH_FAIL", flush=True)

    # 2. Notebook kernel type (fresh slug, flagless GPU).
    if _try_gpu_trick("notebook", _slug_with_tag("nb"), kernel_type="notebook"):
        print("GPU_SMOKE=DONE")
        return True

    # 3. Script kernel with internet disabled (phone/verification-independent).
    if _try_gpu_trick("nointernet", _slug_with_tag("noinet"), internet=False):
        print("GPU_SMOKE=DONE")
        return True

    # 4. Update an existing COMPLETE smoke kernel instead of creating a new one.
    existing = None
    for row in kc.list_my_kernels(limit=50):
        ref = row["ref"]
        if "artgen-gpu-smoke-" not in ref:
            continue
        st, _detail = kc.kernel_status(ref)
        print("KAGGLE_TRICK_EXISTING=%s:%s"
              % (ref.split("/")[-1][:40], st), flush=True)
        if st == "COMPLETE":
            existing = ref
            break
    if existing and _try_gpu_trick("existing", existing):
        print("GPU_SMOKE=DONE")
        return True

    print("KAGGLE_TRICK_RESULT=NONE", flush=True)
    return False


def _sdk_client():
    """Authenticated kagglesdk client (read-only diagnostics; no secret printed)."""
    from kaggle.api.kaggle_api_extended import KaggleApi
    return KaggleApi.build_kaggle_client_with_params(
        args=[], username=KG_USER, password=KG_KEY, api_token=None)


def quota_detail():
    """Print reserved/quota flags hidden by `kaggle quota` (ghost-session check)."""
    try:
        from kagglesdk.kernels.types.kernels_api_service import (
            ApiGetAcceleratorQuotaStatisticsRequest,
        )
        with _sdk_client() as sdk:
            r = sdk.kernels.kernels_api_client.get_accelerator_quota_statistics(
                ApiGetAcceleratorQuotaStatisticsRequest())
        g = r.gpu_quota
        if g is not None:
            print("KAGGLE_QUOTA_DETAIL=gpu used=%s reserved=%s total=%s min=%s pay=%s has_ever_run=%s"
                  % (g.time_used, g.time_reserved, g.total_time_allowed,
                     g.minimum_time_allowed, g.is_pay_to_scale_enabled, g.has_ever_run))
    except Exception as exc:
        print("KAGGLE_QUOTA_DETAIL=unavailable " + type(exc).__name__)


def run_session_probe():
    """Test whether an INTERACTIVE GPU session starts faster than a batch push."""
    from kagglesdk.kernels.types.kernels_api_service import (
        ApiCancelKernelSessionRequest,
        ApiCreateKernelSessionRequest,
        ApiSaveKernelRequest,
    )
    from kagglesdk.kernels.types.kernels_enums import KernelExecutionType
    from kagglesdk.common.types.operations_service import GetOperationRequest

    slug = _slug_with_tag("sess")
    short = slug.split("/")[-1]
    print("KAGGLE_SESSION_PROBE=start slug=%s" % short[:46], flush=True)
    sid = 0
    try:
        with _sdk_client() as sdk:
            k = sdk.kernels.kernels_api_client
            save = ApiSaveKernelRequest()
            save.slug = slug
            save.new_title = short
            save.text = _notebook_json()
            save.language = "python"
            save.kernel_type = "notebook"
            save.is_private = True
            save.kernel_execution_type = KernelExecutionType.QUICK_SAVE
            try:
                sr = k.save_kernel(save)
                err = getattr(sr, "error", "") or ""
                if err:
                    print("KAGGLE_SESSION_SAVE=REFUSED " + " ".join(kc.mask(str(err)).split())[:160])
                    raise SystemExit(1)
                print("KAGGLE_SESSION_SAVE=OK", flush=True)
            except SystemExit:
                raise
            except Exception as exc:
                msg = " ".join(kc.mask(str(exc)).split())[:160]
                print("KAGGLE_SESSION_SAVE=FAIL " + msg)
                raise SystemExit(1)

            req = ApiCreateKernelSessionRequest()
            req.slug = slug
            req.language = "python"
            req.kernel_type = "notebook"
            req.enable_internet = True
            req.machine_shape = "NvidiaTeslaT4"
            try:
                op = k.create_kernel_session(req)
            except Exception as exc:
                msg = " ".join(kc.mask(str(exc)).split())[:160]
                print("KAGGLE_SESSION_CREATE=FAIL " + msg)
                raise SystemExit(1)
            op_err = getattr(op, "error", None)
            if op_err:
                print("KAGGLE_SESSION_CREATE=REFUSED "
                      + " ".join(kc.mask(str(op_err)).split())[:160])
                raise SystemExit(1)
            try:
                sid = int((op.metadata or {})["kernelSessionId"])
            except Exception:
                sid = 0
            print("KAGGLE_SESSION_CREATE=OK id=%d" % sid, flush=True)

            deadline = time.time() + 150
            ready = False
            while time.time() < deadline:
                go = GetOperationRequest()
                go.name = str(op.name)
                g = sdk.common.operations_client.get_operation(go)
                if g.done:
                    ge = getattr(g, "error", None)
                    if ge:
                        print("KAGGLE_SESSION_STATE=ERROR "
                              + " ".join(kc.mask(str(ge)).split())[:160])
                    else:
                        ready = True
                        resp = g.response or {}
                        shape = resp.get("machineShape") or resp.get("machine_shape") or "?"
                        print("KAGGLE_SESSION_STATE=READY shape=%s" % str(shape)[:40])
                    break
                print("KAGGLE_SESSION_STATE=WAITING elapsed=%ds"
                      % int(150 - max(0, deadline - time.time())), flush=True)
                time.sleep(15)
            else:
                print("KAGGLE_SESSION_STATE=TIMEOUT waited=150s")

            if sid:
                try:
                    cancel = ApiCancelKernelSessionRequest()
                    cancel.kernel_session_id = sid
                    k.cancel_kernel_session(cancel)
                    print("KAGGLE_SESSION_CANCELLED=OK", flush=True)
                except Exception as exc:
                    print("KAGGLE_SESSION_CANCELLED=FAIL "
                          + " ".join(kc.mask(str(exc)).split())[:120])
    finally:
        if kc.delete_kernel(slug):
            print("KAGGLE_SESSION_CLEANED=" + short[:46], flush=True)
    return ready


def main():
    if QUERY_KERNEL.lower() == "matrix":
        if run_matrix():
            return
        raise SystemExit(1)

    if QUERY_KERNEL.lower() in ("session", "interactive"):
        print("GPU_SMOKE interactive-session probe")
        kaggle_setup()
        kaggle_auth()
        kaggle_quota()
        quota_detail()
        ok = run_session_probe()
        print("GPU_SMOKE=" + ("DONE" if ok else "FAIL"))
        if not ok:
            raise SystemExit(1)
        return

    if QUERY_KERNEL.lower() in ("list", "status", "kernels"):
        # Read-only account probe: print every owned kernel and its live state.
        # No push, no delete, no GPU queue entry.
        print("GPU_SMOKE status probe")
        kaggle_setup()
        kaggle_auth()
        kaggle_quota()
        rows = kc.list_my_kernels(limit=50)
        print("KAGGLE_OWNED=%d" % len(rows))
        for row in rows[:20]:
            state, _detail = kc.kernel_status(row["ref"])
            print("KAGGLE_STATUS_ROW=%s:%s"
                  % (row["ref"].split("/")[-1][:46], state))
        print("GPU_SMOKE=DONE")
        return

    if QUERY_KERNEL:
        # Read-only probe of an existing kernel (no new queue entry).
        slug = QUERY_KERNEL if "/" in QUERY_KERNEL else KG_USER + "/" + QUERY_KERNEL
        print("GPU_SMOKE query kernel=%s" % slug)
        kaggle_setup()
        kaggle_auth()
        budget = _wait_budget()
        state, last = kaggle_wait(slug, budget, budget)
        state = _finish_wait(state, last, budget)
        if state != "COMPLETE":
            kaggle_diag(slug)
            raise SystemExit(1)
        kaggle_verify(slug)
        print("GPU_SMOKE=DONE")
        return

    print("GPU_SMOKE start kernel=%s mode=%s" % (SLUG, GPU_MODE))
    hf_check()
    kaggle_setup()
    kaggle_auth()
    kaggle_quota()
    slug = kaggle_push()

    # Flagless `enable_gpu` uses the default T4 pool (starts in seconds). If a
    # fresh kernel is still QUEUED after the short stuck window, delete that
    # dead entry and push a NEW slug (never reuse the stuck one), bounded.
    stuck = _stuck_queue_sec()
    budget = _wait_budget()
    state, last = "TIMEOUT_QUEUE", ""
    for attempt in range(1, MAX_REPUSH + 2):
        state, last = kaggle_wait(slug, stuck, budget)
        if state != "TIMEOUT_QUEUE" or attempt > MAX_REPUSH:
            break
        print("KAGGLE_QUEUE_STUCK=%ds attempt=%d" % (stuck, attempt))
        if kc.delete_kernel(slug, timeout=CALL_TIMEOUT):
            print("KAGGLE_STUCK_CLEANED=" + slug.split("/")[-1][:46])
        time.sleep(3)
        slug = kaggle_push(repush_attempt=attempt)

    waited = (attempt * stuck) if state == "TIMEOUT_QUEUE" else budget
    state = _finish_wait(state, last, waited)
    if state != "COMPLETE":
        kaggle_diag(slug)
        # Leave nothing QUEUED behind: that is what stalled later runs.
        if kc.delete_kernel(slug):
            print("KAGGLE_SMOKE_CLEANED=" + slug.split("/")[-1][:46])
        raise SystemExit(1)
    kaggle_verify(slug)
    if kc.delete_kernel(slug):
        print("KAGGLE_SMOKE_CLEANED=" + slug.split("/")[-1][:46])
    print("GPU_SMOKE=DONE")


if __name__ == "__main__":
    main()
