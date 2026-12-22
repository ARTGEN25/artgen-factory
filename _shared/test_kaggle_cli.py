#!/usr/bin/env python3
"""Deterministic tests for the Kaggle CLI compatibility layer.

Regression target (gpu-smoke run 50817538627, 2026-12-21):
  * "kaggle<2" installed 1.8.4, whose version warning prints literal
    {current_version} / {latest_version_str} braces into every command output
  * 1.8.4 has no `kernels logs` -> "invalid choice: 'logs'"
  * 1.8.4 has no `quota` -> KAGGLE_QUOTA=UNAVAILABLE
  * `kernels list -v` has no status column in 1.x or 2.x, so stale-kernel
    cleanup silently deleted nothing
  * the 240s wait was too short for a queued T4 (TIMEOUT while QUEUED)

No network, no real credentials: a fake `kaggle` executable is put on PATH.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import kaggle_cli as kc  # noqa: E402
import kaggle_3d as k3  # noqa: E402
import kaggle_visuals as kv  # noqa: E402

NOISE_V1 = (
    "Warning: Looks like you're using an outdated `kaggle`` version "
    "(installed: {current_version}), please consider upgrading to the latest "
    "version ({latest_version_str})"
)
NOISE_V2 = (
    "Warning: Looks like you're using an outdated `kaggle` version "
    "(installed: 2.2.3), please consider upgrading to the latest version (2.2.5)"
)

FAKE_KAGGLE = r'''#!/usr/bin/env python3
import json, os, sys

NOISE_V1 = (
    "Warning: Looks like you're using an outdated `kaggle`` version "
    "(installed: {current_version}), please consider upgrading to the latest "
    "version ({latest_version_str})"
)
args = sys.argv[1:]
mode = os.environ.get("KFAKE_MODE", "v2")
noise = os.environ.get("KFAKE_NOISE", "") == "1"
user = os.environ.get("KFAKE_USER", "alice")
deleted = os.environ.get("KFAKE_DELETED", "")

def emit(text):
    if noise:
        print(NOISE_V1)
    sys.stdout.write(text)
    if not text.endswith("\n"):
        sys.stdout.write("\n")

def status_for(slug):
    table = json.loads(os.environ.get("KFAKE_STATUS_MAP", "{}"))
    return table.get(slug, "QUEUED")

if args[:1] == ["--version"]:
    print("Kaggle CLI 2.2.5")
    sys.exit(0)

if args and args[0] == "quota":
    if mode == "v1":
        emit("Error: No such command 'quota'.")
        sys.exit(2)
    emit("resource,used,remaining,total,refresh_at\nGPU,1.50h,28.50h,30.00h,2026-12-27T00:00:00+00:00")
    sys.exit(0)

if args[:2] == ["kernels", "list"]:
    if os.environ.get("KFAKE_LIST_EMPTY", "") == "1":
        emit("ref,title,author,lastRunTime,totalVotes")
        sys.exit(0)
    emit("ref,title,author,lastRunTime,totalVotes\n"
         "%s/artgen-gpu-smoke-1,GPU Smoke,%s,2026-12-21 14:00:00,0\n"
         "%s/artgen-3d-old,3D,%s,2026-12-21 13:00:00,0\n"
         "%s/artgen-vis-run,Vis,%s,2026-12-21 12:00:00,0\n"
         "%s/other-kernel,Other,%s,2026-12-21 11:00:00,0" % (user, user, user, user, user, user, user, user))
    sys.exit(0)

if args[:2] == ["kernels", "status"]:
    slug = args[2]
    short = slug.split("/")[-1]
    if os.environ.get("KFAKE_QUEUE_ONCE", "") == "1":
        counter = os.environ.get("KFAKE_COUNTER", "")
        count = 0
        if counter:
            try:
                count = int(open(counter).read().strip() or "0")
            except Exception:
                count = 0
            with open(counter, "w") as fh:
                fh.write(str(count + 1))
        state = "QUEUED" if (count + 1) <= int(os.environ.get("KFAKE_QUEUE_CALLS", "3")) else "COMPLETE"
    else:
        state = status_for(short)
    emit('%s has status "KernelWorkerStatus.%s"' % (slug, state))
    if state == "ERROR":
        emit('Failure message: "kernel died: CUDA init failed"')
    sys.exit(0)

if args[:2] == ["kernels", "logs"]:
    if mode == "v1":
        emit("usage: kaggle kernels [-h] {list,files,get,init,push,pull,output,status,update,delete}\n"
             "kaggle kernels: error: argument command: invalid choice: 'logs'")
        sys.exit(2)
    emit("[14:01:02] starting kernel\nKAGGLE_PROBE: CUDA=True DEV=Tesla T4")
    sys.exit(0)

if args[:2] == ["kernels", "delete"]:
    if deleted:
        with open(deleted, "a") as fh:
            fh.write(args[2] + "\n")
    emit("Kernel deleted: %s" % args[2])
    sys.exit(0)

if args[:2] == ["kernels", "push"]:
    if "--accelerator" in args:
        emit("Kernel push error: explicit accelerator not allowed in smoke")
        sys.exit(1)
    folder = "."
    if "-p" in args:
        folder = args[args.index("-p") + 1]
    meta_path = os.path.join(folder, "kernel-metadata.json")
    if not os.path.isfile(meta_path):
        emit("Kernel push error: missing metadata")
        sys.exit(1)
    meta = json.load(open(meta_path))
    if not meta.get("enable_gpu") or "machine_shape" in meta:
        emit("Kernel push error: metadata must use enable_gpu without machine_shape")
        sys.exit(1)
    log = os.environ.get("KFAKE_PUSH_LOG", "")
    if log:
        with open(log, "a") as fh:
            fh.write(json.dumps({"args": args, "meta": meta}) + "\n")
    emit("Kernel push: OK")
    sys.exit(0)

if args[:2] == ["kernels", "output"]:
    dest = os.getcwd()
    if "-p" in args:
        dest = args[args.index("-p") + 1]
    os.makedirs(dest, exist_ok=True)
    payload = os.environ.get("KFAKE_PROBE", "CUDA=True DEV=Tesla T4")
    if os.environ.get("KFAKE_NO_PROBE", "") == "1":
        emit("Downloading output files")
        sys.exit(0)
    with open(os.path.join(dest, "gpu_ok.txt"), "w") as fh:
        fh.write(payload + "\n")
    emit("Downloading output files")
    sys.exit(0)

emit("unexpected fake kaggle invocation: %r" % (args,))
sys.exit(3)
'''


def _make_fake_bin(tmp):
    bin_dir = os.path.join(tmp, "bin")
    os.makedirs(bin_dir, exist_ok=True)
    path = os.path.join(bin_dir, "kaggle")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(FAKE_KAGGLE)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bin_dir


class _Env:
    """Temporarily prepend a fake bin dir to PATH and set KFAKE_* vars."""

    def __init__(self, bin_dir, **extra):
        self.bin_dir = bin_dir
        self.extra = {k: str(v) for k, v in extra.items()}

    def __enter__(self):
        self._old = {k: os.environ.get(k) for k in list(self.extra) + ["PATH", "KAGGLE_USERNAME", "KAGGLE_KEY"]}
        for key, val in self.extra.items():
            os.environ[key] = val
        os.environ["PATH"] = self.bin_dir + os.pathsep + os.environ.get("PATH", "")
        os.environ.setdefault("KAGGLE_USERNAME", "alice")
        os.environ.setdefault("KAGGLE_KEY", "fake-key")
        return self

    def __exit__(self, *exc):
        for key, val in self._old.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        return False


# ---------------------------------------------------------------------------


def test_parse_status_and_noise():
    noisy_q = NOISE_V1 + '\nalice/artgen-x has status "KernelWorkerStatus.QUEUED"'
    assert kc.parse_status(noisy_q)[0] == "QUEUED", kc.parse_status(noisy_q)
    assert kc.parse_status('a/b has status "KernelWorkerStatus.COMPLETE"')[0] == "COMPLETE"
    assert kc.parse_status('a/b has status "KernelWorkerStatus.RUNNING"')[0] == "RUNNING"
    assert kc.parse_status('a/b has status "KernelWorkerStatus.ERROR"')[0] == "ERROR"
    assert kc.parse_status('a/b has status "KernelWorkerStatus.CANCEL_ACKNOWLEDGED"')[0] == "CANCEL"
    assert kc.parse_status(NOISE_V2)[0] == "UNKNOWN"

    assert kc.is_noise(NOISE_V1) and kc.is_noise(NOISE_V2)
    cleaned = kc.strip_noise(NOISE_V1 + "\nreal line\n" + NOISE_V2)
    assert cleaned == "real line", repr(cleaned)
    assert "{current_version}" not in cleaned

    fail = 'a/b has status "KernelWorkerStatus.ERROR"\nFailure message: "boom alice/k"'
    assert kc.failure_message(fail, "alice") == "boom ***/k", kc.failure_message(fail, "alice")

    assert kc.mask("alice/artgen-1", "alice") == "***/artgen-1"
    assert kc.mask("alice/artgen-1", "alice") != "alice/artgen-1"


def test_wait_for_budgets():
    # Fake clock: each status probe advances 15s.
    def make(states):
        box = {"t": 0.0, "i": 0, "text": [states]}

        def clock():
            box["t"] += 15
            return box["t"]

        return box, clock

    def _no_sleep(_s):
        pass

    # COMPLETE is returned immediately.
    box, clock = make(None)
    with _Env(_make_fake_bin(tempfile.mkdtemp(prefix="kgc_")),
              KFAKE_STATUS_MAP=json.dumps({"artgen-x": "COMPLETE"})):
        state, detail = kc.wait_for("alice/artgen-x", 60, 60, poll=15,
                                    clock=clock, sleep=_no_sleep)
    assert state == "COMPLETE", (state, detail)

    # RUNNING past run_wait -> TIMEOUT_RUN.
    with _Env(_make_fake_bin(tempfile.mkdtemp(prefix="kgc_")),
              KFAKE_STATUS_MAP=json.dumps({"artgen-y": "RUNNING"})):
        state, _detail = kc.wait_for("alice/artgen-y", 60, 45, poll=15,
                                     clock=clock, sleep=_no_sleep)
    assert state == "TIMEOUT_RUN", state

    # QUEUED past queue_wait -> TIMEOUT_QUEUE (distinct from a run timeout).
    box2, clock2 = make(None)
    with _Env(_make_fake_bin(tempfile.mkdtemp(prefix="kgc_")),
              KFAKE_STATUS_MAP=json.dumps({"artgen-z": "QUEUED"})):
        state, detail = kc.wait_for("alice/artgen-z", 45, 45, poll=15,
                                    clock=clock2, sleep=_no_sleep)
    assert state == "TIMEOUT_QUEUE", (state, detail)


def test_cli_v2_paths():
    tmp = tempfile.mkdtemp(prefix="kgc_v2_")
    try:
        bin_dir = _make_fake_bin(tmp)
        deleted = os.path.join(tmp, "deleted.txt")
        with _Env(bin_dir, KFAKE_MODE="v2", KFAKE_NOISE="1", KFAKE_DELETED=deleted,
                  KFAKE_STATUS_MAP=json.dumps({
                      "artgen-gpu-smoke-1": "QUEUED",
                      "artgen-3d-old": "QUEUED",
                      "artgen-vis-run": "RUNNING",
                      "other-kernel": "QUEUED",
                  })):
            assert kc.cli_version() == "2.2.5"
            rows = kc.list_my_kernels(limit=10)
            assert rows and rows[0]["ref"] == "alice/artgen-gpu-smoke-1", rows
            assert "last_run" in rows[0]
            logs = kc.kernel_logs("alice/artgen-gpu-smoke-1")
            assert "KAGGLE_PROBE: CUDA=True DEV=Tesla T4" in logs, logs
            assert "outdated" not in logs and "{current_version}" not in logs
            quota = kc.quota_lines()
            assert quota and quota[0].startswith("resource,"), quota
            assert "GPU" in quota[1] and "***" not in quota[1]
            # only the QUEUED artgen sibling is stale; running + non-artgen + current excluded
            stale = kc.queued_stale_refs("alice/artgen-gpu-smoke-1")
            assert stale == ["alice/artgen-3d-old"], stale
            assert kc.delete_kernel(stale[0]) is True
            assert "alice/artgen-3d-old" in open(deleted).read()
            state, detail = kc.kernel_status("alice/artgen-vis-run")
            assert state == "RUNNING" and "alice" not in detail, (state, detail)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_cli_v1_degrades():
    tmp = tempfile.mkdtemp(prefix="kgc_v1_")
    try:
        bin_dir = _make_fake_bin(tmp)
        with _Env(bin_dir, KFAKE_MODE="v1", KFAKE_NOISE="1",
                  KFAKE_STATUS_MAP=json.dumps({"artgen-x": "COMPLETE"})):
            # 1.x: no logs / no quota -> empty, never an exception or CLI noise
            assert kc.kernel_logs("alice/artgen-x") == ""
            assert kc.quota_lines() == []
            # status still parses through the literal-brace warning
            state, detail = kc.kernel_status("alice/artgen-x")
            assert state == "COMPLETE", (state, detail)
            assert "{current_version}" not in detail
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_helpers_v1_v2():
    tmp = tempfile.mkdtemp(prefix="kgc_h_")
    try:
        bin_dir = _make_fake_bin(tmp)
        out_dir = os.path.join(tmp, "kg_3d_out")
        os.environ["KAGGLE_OUT_DIR"] = out_dir  # restored by _Env? set explicitly below
        deleted = os.path.join(tmp, "deleted.txt")
        smap = json.dumps({"artgen-3d-old": "QUEUED", "artgen-vis-run": "COMPLETE",
                           "artgen-x": "COMPLETE"})
        with _Env(bin_dir, KFAKE_MODE="v2", KFAKE_NOISE="1", KFAKE_DELETED=deleted,
                  KFAKE_STATUS_MAP=smap):
            # 3d: log tail + stale cleanup + recent_states all noise-free and working
            tail = k3.kernel_log_tail("alice/artgen-x")
            assert "KAGGLE_PROBE" in tail and "outdated" not in tail, tail
            removed = k3.cleanup_stale("alice/artgen-3d-new")
            assert removed == 2, removed
            done = open(deleted).read()
            assert "alice/artgen-gpu-smoke-1" in done and "alice/artgen-3d-old" in done
            assert "artgen-vis-run" not in done, "RUNNING kernel must never be deleted"
            recent = k3.recent_states()
            assert "queued=" in recent and "artgen-3d-old" in recent, recent
            # visuals: status loop returns COMPLETE even with noise present
            state, _last = kv.wait_for("alice/artgen-vis-run")
            assert state == "COMPLETE", state
        with _Env(bin_dir, KFAKE_MODE="v1", KFAKE_NOISE="1",
                  KFAKE_STATUS_MAP=json.dumps({"artgen-x": "COMPLETE"})):
            # 1.x has no logs command: empty string, no traceback
            assert k3.kernel_log_tail("alice/artgen-x") == ""
            state, _last = kv.wait_for("alice/artgen-x")
            assert state == "COMPLETE", state
    finally:
        os.environ.pop("KAGGLE_OUT_DIR", None)
        shutil.rmtree(tmp, ignore_errors=True)


def _run_smoke(tmp, bin_dir, status_map, probe="CUDA=True DEV=Tesla T4", no_probe=False,
               extra=None):
    home = os.path.join(tmp, "home")
    os.makedirs(home, exist_ok=True)
    out_dir = "/tmp/kg_out"
    shutil.rmtree(out_dir, ignore_errors=True)
    env = dict(os.environ)
    env.update({
        "PATH": bin_dir + os.pathsep + env.get("PATH", ""),
        "HOME": home,
        "KAGGLE_USERNAME": "alice",
        "KAGGLE_KEY": "fake-key",
        "HF_TOKEN": "",
        "QUERY_KERNEL": "alice/artgen-test",
        "KFAKE_MODE": "v2",
        "KFAKE_NOISE": "1",
        "KFAKE_STATUS_MAP": json.dumps(status_map),
        "KFAKE_PROBE": probe,
    })
    if no_probe:
        env["KFAKE_NO_PROBE"] = "1"
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    try:
        return subprocess.run([sys.executable, os.path.join(HERE, "gpu_smoke.py")],
                              capture_output=True, text=True, timeout=120, env=env)
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def test_gpu_smoke_query_e2e():
    tmp = tempfile.mkdtemp(prefix="kgc_e2e_")
    try:
        bin_dir = _make_fake_bin(tmp)
        p = _run_smoke(tmp, bin_dir, {"artgen-test": "COMPLETE"})
        out = p.stdout + p.stderr
        assert p.returncode == 0, out
        for needle in ("KAGGLE_CLI=2.2.5", "KAGGLE_AUTH=OK", "KAGGLE_STATUS=COMPLETE",
                       "KAGGLE_GPU=OK", "GPU_SMOKE=DONE"):
            assert needle in out, (needle, out)
        assert "KAGGLE_PROBE=CUDA=True DEV=Tesla T4" in out, out
        # the exact noise that poisoned run 50817538627 must never be printed
        assert "{current_version}" not in out, out
        assert "outdated `kaggle`" not in out, out

        # error status surfaces the failure message + kernel log, exit 1
        p2 = _run_smoke(tmp, bin_dir, {"artgen-test": "ERROR"})
        out2 = p2.stdout + p2.stderr
        assert p2.returncode != 0, out2
        assert "KAGGLE_STATUS=ERROR" in out2, out2
        assert "KAGGLE_KERNEL_LOG=unavailable" not in out2, out2
        assert "KAGGLE_KERNEL_LOG=" in out2, out2
        assert "outdated" not in out2 and "{current_version}" not in out2, out2

        # COMPLETE but probe proves no GPU -> hard failure (unchanged contract)
        p3 = _run_smoke(tmp, bin_dir, {"artgen-test": "COMPLETE"},
                        probe="CUDA=False DEV=NONE")
        assert p3.returncode != 0 and "KAGGLE_GPU=FAIL" in (p3.stdout + p3.stderr)

        # Push once flagless, wait while QUEUED, then COMPLETE (no churn repush).
        counter = os.path.join(tmp, "status_count.txt")
        push_log = os.path.join(tmp, "push_log.jsonl")
        p4 = _run_smoke(
            tmp, bin_dir, {"artgen-test": "COMPLETE"},
            extra={
                "QUERY_KERNEL": "",
                "KFAKE_LIST_EMPTY": "1",
                "KFAKE_QUEUE_ONCE": "1",
                "KFAKE_QUEUE_CALLS": "1",
                "KFAKE_COUNTER": counter,
                "KFAKE_PUSH_LOG": push_log,
                "GPU_SMOKE_BATCH_PROBE_SEC": "60",
                "GPU_SMOKE_POLL_SEC": "1",
            })
        out4 = p4.stdout + p4.stderr
        assert p4.returncode == 0, out4
        assert "KAGGLE_QUEUE_STUCK=" not in out4, out4
        assert "KAGGLE_REPUSH=" not in out4, out4
        assert "KAGGLE_STATUS=COMPLETE" in out4, out4
        assert "KAGGLE_STATUS=TIMEOUT" not in out4, out4
        assert "KAGGLE_GPU=OK" in out4, out4
        assert "KAGGLE_MACHINE=enable_gpu" in out4, out4
        pushes = [json.loads(ln) for ln in open(push_log) if ln.strip()]
        assert len(pushes) == 1, pushes
        for p in pushes:
            assert "--accelerator" not in p["args"], p["args"]
            assert p["meta"]["enable_gpu"] is True and "machine_shape" not in p["meta"], p["meta"]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_static_contracts():
    smoke_wf = open(os.path.join(REPO, ".github/workflows/gpu-smoke.yml"), encoding="utf-8").read()
    video_wf = open(os.path.join(REPO, ".github/workflows/video-studio.yml"), encoding="utf-8").read()
    assert kc.KAGGLE_PIN == "kaggle==2.2.5", kc.KAGGLE_PIN
    assert '"kaggle==2.2.5"' in smoke_wf, "gpu-smoke.yml must pin kaggle 2.2.5"
    assert '"kaggle==2.2.5"' in video_wf, "video-studio.yml must pin kaggle 2.2.5"
    assert "kaggle<2" not in smoke_wf and "kaggle<2" not in video_wf, "old kaggle<2 pin is back"
    assert video_wf.count("cp _shared/kaggle_cli.py /tmp/video_work/kaggle_cli.py") == 2, \
        "both video work dirs must copy kaggle_cli.py"
    assert video_wf.count("cp _shared/kaggle_session.py /tmp/video_work/kaggle_session.py") == 2, \
        "both video work dirs must copy kaggle_session.py"
    assert "websocket-client" in video_wf, \
        "video-studio.yml must install websocket-client for interactive fallback"
    for name in ("kaggle_visuals.py", "kaggle_3d.py"):
        vsrc = open(os.path.join(HERE, name), encoding="utf-8").read()
        assert '"--accelerator", ACCEL' not in vsrc and '"machine_shape": ACCEL' not in vsrc, \
            name + " must use flagless enable_gpu batch pushes"
        assert "BATCH_PROBE_SEC" in vsrc and "kaggle_session" in vsrc, name
    import re
    m = re.search(r"timeout-minutes:\s*(\d+)", smoke_wf)
    assert m and int(m.group(1)) >= 20, "gpu-smoke job timeout must cover the 12-min queue budget"

    for name in ("gpu_smoke.py", "kaggle_visuals.py", "kaggle_3d.py"):
        src = open(os.path.join(HERE, name), encoding="utf-8").read()
        assert "import kaggle_cli as kc" in src, name + " must use kaggle_cli"
        assert '"kernels", "logs"' not in src, name + " must not call kernels logs directly"
        assert '"kaggle", "kernels"' not in src, name + " must go through kaggle_cli.run"
    gs = open(os.path.join(HERE, "gpu_smoke.py"), encoding="utf-8").read()
    assert "WAIT_SECONDS = 3600" in gs, "gpu-smoke wait budget must cover a real T4 run"
    assert "BATCH_PROBE_SEC = 45" in gs, "gpu-smoke batch queue probe window changed unexpectedly"
    assert "def run_interactive_gpu_probe" in gs, \
        "gpu-smoke must fall back to an interactive T4 session when the batch queue is stuck"
    assert "websocket-client" in smoke_wf, "gpu-smoke.yml must install websocket-client for Jupyter execute"
    assert '"--accelerator", ACCEL' not in gs and '"machine_shape": ACCEL' not in gs, \
        "explicit T4 accelerator/machine_shape sends batch runs to a long queue"
    assert 'GPU_MODE = "enable_gpu"' in gs, "gpu-smoke must select default T4 via enable_gpu only"


def main():
    tests = [("parse_status + noise + mask", test_parse_status_and_noise),
             ("wait_for queue/run budgets", test_wait_for_budgets),
             ("CLI 2.2.5 paths (logs/quota/stale)", test_cli_v2_paths),
             ("CLI 1.8.4 degrades without noise", test_cli_v1_degrades),
             ("3d/visuals helpers v1+v2", test_helpers_v1_v2),
             ("gpu_smoke query e2e", test_gpu_smoke_query_e2e),
             ("workflow static contracts", test_static_contracts)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS " + name)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print("FAIL %s: %s" % (name, exc))
    print("\nRESULT pass=%d fail=%d" % (len(tests) - failed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
