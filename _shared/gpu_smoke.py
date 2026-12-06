import os, json, time, inspect, shutil, subprocess
from kaggle.api.kaggle_api_extended import KaggleApi

kg_user = os.environ.get("KAGGLE_USERNAME", "")
kg_key = os.environ.get("KAGGLE_KEY", "")

kdir = os.path.expanduser("~/.kaggle")
os.makedirs(kdir, exist_ok=True)
kjson = os.path.join(kdir, "kaggle.json")
with open(kjson, "w") as f:
    json.dump({"username": kg_user, "key": kg_key}, f)
os.chmod(kjson, 0o600)

api = KaggleApi()
api.authenticate()
src = inspect.getsource(api.kernels_push)
keys = [ln.strip() for ln in src.splitlines() if any(w in ln.lower() for w in ("gpu", "accel", "machine", "internet"))]
print("CLI_KEYS=" + " ; ".join(keys)[:220])

os.makedirs("/tmp/kg_pull", exist_ok=True)
subprocess.run(["kaggle", "kernels", "pull", f"{kg_user}/artgen-gpu-smoke", "-p", "/tmp/kg_pull", "-m"], capture_output=True)
pmeta = "/tmp/kg_pull/kernel-metadata.json"
if os.path.exists(pmeta):
    pm = json.load(open(pmeta))
    pm.pop("id", None)
    pm.pop("author", None)
    print("SERVER_META=" + json.dumps({k: pm.get(k) for k in ("enable_gpu", "enable_internet", "accelerator", "machine_shape") if k in pm}))

os.makedirs("/tmp/kg_v2", exist_ok=True)
os.makedirs("/tmp/kg_out2", exist_ok=True)
slug = f"{kg_user}/artgen-gpu-smoke-v2"
meta = {
    "id": slug,
    "title": "artgen-gpu-smoke-v2",
    "code_file": "smoke.py",
    "language": "python",
    "kernel_type": "script",
    "is_private": True,
    "enable_gpu": "true",
    "enable_tpu": "false",
    "enable_internet": "true",
    "dataset_sources": [],
    "competition_sources": [],
    "kernel_sources": []
}
if "accelerator" in src.lower():
    meta["accelerator"] = "NvidiaTeslaP100"
if "machine_shape" in src.lower():
    meta["machine_shape"] = "NvidiaTeslaP100"

with open("/tmp/kg_v2/kernel-metadata.json", "w") as f:
    json.dump(meta, f, indent=2)

lines = [
    "import shutil, subprocess",
    "info = []",
    "try:",
    "    import torch",
    "    avail = torch.cuda.is_available()",
    "    dev = torch.cuda.get_device_name(0) if avail else 'NONE'",
    "    info.append(f'CUDA={avail} DEV={dev}')",
    "except Exception as e:",
    "    info.append(f'TORCH_ERR={e}')",
    "nsmi = shutil.which('nvidia-smi') or '/usr/bin/nvidia-smi'",
    "try:",
    "    out = subprocess.check_output([nsmi, '--query-gpu=name,memory.total', '--format=csv,noheader']).decode().strip()",
    "    info.append('SMI=' + out)",
    "except Exception as e:",
    "    info.append('SMI_ERR=' + str(e))",
    "res = ' | '.join(info)",
    "print('KAGGLE_PROBE:', res)",
    "with open('gpu_ok.txt', 'w') as f:",
    "    f.write(res + '\\n')",
]
with open("/tmp/kg_v2/smoke.py", "w") as f:
    f.write("\n".join(lines) + "\n")

push = subprocess.run(["kaggle", "kernels", "push", "-p", "/tmp/kg_v2"], capture_output=True, text=True)
if push.returncode != 0:
    print("KAGGLE_PUSH=FAIL", (push.stderr or push.stdout).replace("\n", " ")[:180])
    raise SystemExit(1)
print("KAGGLE_PUSH=OK")

state = "TIMEOUT"
for _ in range(48):
    st = subprocess.run(["kaggle", "kernels", "status", slug], capture_output=True, text=True)
    txt = (st.stdout + " " + st.stderr).lower()
    if "complete" in txt:
        state = "COMPLETE"
        break
    if "error" in txt or "cancel" in txt:
        state = "ERROR"
        break
    time.sleep(5)
print("KAGGLE_STATUS=" + state)
if state != "COMPLETE":
    print("RAW_ST=" + (st.stdout + " " + st.stderr).replace("\n", " ")[:160])
    raise SystemExit(1)

subprocess.run(["kaggle", "kernels", "output", slug, "-p", "/tmp/kg_out2"], check=False)
gfile = "/tmp/kg_out2/gpu_ok.txt"
print("KAGGLE_GPU=" + (open(gfile).read().strip() if os.path.exists(gfile) else "MISSING"))
