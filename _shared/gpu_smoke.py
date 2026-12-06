import os, json, time, urllib.request, subprocess

hf_tok = os.environ.get("HF_TOKEN", "")
kg_user = os.environ.get("KAGGLE_USERNAME", "")
kg_key = os.environ.get("KAGGLE_KEY", "")

# 1. Hugging Face Auth + ZeroGPU
req = urllib.request.Request("https://huggingface.co/api/whoami-v2", headers={"Authorization": f"Bearer {hf_tok}"})
try:
    with urllib.request.urlopen(req, timeout=15) as r:
        d = json.loads(r.read().decode())
    print("HF_AUTH=OK type=" + str(d.get("type", "user")))
except Exception as e:
    print("HF_AUTH=FAIL", str(e)[:100])
    raise SystemExit(1)

try:
    from gradio_client import Client
    c = Client("black-forest-labs/FLUX.1-schnell", token=hf_tok)
    res = c.predict(prompt="a tiny glowing blue cube in space, 3d render", api_name="/infer")
    path = res[0] if isinstance(res, (list, tuple)) else res
    sz = os.path.getsize(str(path)) if path and os.path.exists(str(path)) else 0
    print(f"HF_ZEROGPU=OK bytes={sz}")
except Exception as e:
    print("HF_ZEROGPU=WARN", str(e).replace("\n", " ")[:120])

# 2. Kaggle Auth + Real GPU Kernel
kdir = os.path.expanduser("~/.kaggle")
os.makedirs(kdir, exist_ok=True)
kjson = os.path.join(kdir, "kaggle.json")
with open(kjson, "w") as f:
    json.dump({"username": kg_user, "key": kg_key}, f)
os.chmod(kjson, 0o600)

auth = subprocess.run(["kaggle", "kernels", "list", "-m"], capture_output=True, text=True)
if auth.returncode != 0:
    print("KAGGLE_AUTH=FAIL", (auth.stderr or auth.stdout).replace("\n", " ")[:120])
    raise SystemExit(1)
print("KAGGLE_AUTH=OK")

os.makedirs("/tmp/kg_smoke", exist_ok=True)
os.makedirs("/tmp/kg_out", exist_ok=True)
slug = f"{kg_user}/artgen-gpu-smoke"
meta = {
    "id": slug,
    "title": "artgen-gpu-smoke",
    "code_file": "smoke.py",
    "language": "python",
    "kernel_type": "script",
    "is_private": True,
    "enable_gpu": True,
    "enable_tpu": False,
    "enable_internet": False,
    "dataset_sources": [],
    "competition_sources": [],
    "kernel_sources": [],
}
with open("/tmp/kg_smoke/kernel-metadata.json", "w") as f:
    json.dump(meta, f, indent=2)

kernel_lines = [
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
with open("/tmp/kg_smoke/smoke.py", "w") as f:
    f.write("\n".join(kernel_lines) + "\n")

push = subprocess.run(["kaggle", "kernels", "push", "-p", "/tmp/kg_smoke"], capture_output=True, text=True)
if push.returncode != 0:
    print("KAGGLE_PUSH=FAIL", (push.stderr or push.stdout).replace("\n", " ")[:150])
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
    print("KAGGLE_RAW_STATUS=" + (st.stdout + " " + st.stderr).replace("\n", " ")[:180])
    subprocess.run(["kaggle", "kernels", "output", slug, "-p", "/tmp/kg_out"], check=False)
    import glob
    for lf in glob.glob("/tmp/kg_out/*.log"):
        print("KAGGLE_LOG=" + " | ".join(open(lf).read().splitlines()[-10:])[:220])
    raise SystemExit(1)

subprocess.run(["kaggle", "kernels", "output", slug, "-p", "/tmp/kg_out"], check=False)
gfile = "/tmp/kg_out/gpu_ok.txt"
if os.path.exists(gfile) and os.path.getsize(gfile) > 0:
    dev = open(gfile).read().strip().replace("\n", " ")
    print("KAGGLE_GPU=OK device=" + dev)
else:
    print("KAGGLE_GPU=FAIL no gpu_ok.txt")
    raise SystemExit(1)
