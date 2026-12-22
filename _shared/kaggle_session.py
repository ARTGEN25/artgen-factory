#!/usr/bin/env python3
"""_shared/kaggle_session.py - interactive T4 session fallback for Kaggle.

The Kaggle BATCH GPU queue has been hours long (two single pushes stayed
QUEUED >60m; explicit T4 accelerator/machine_shape requests are routed to an
even slower separate queue). gpu_smoke proved the workable pattern on the same
account: push a flagless `enable_gpu: true` kernel, probe the batch queue for
only ~45s, then delete it if it is still QUEUED and run the same code inside an
INTERACTIVE T4 session (QUICK_SAVE notebook + create_kernel_session with
machine_shape="NvidiaTeslaT4" + Jupyter kernel websocket), which became READY
in ~20-30s.

This module owns that shared SDK/Jupyter path for Video Studio's
kaggle_visuals.py and kaggle_3d.py. Artifact transfer from the session uses
base64 chunk markers emitted on stdout by ``emit_artifact_footer`` and parsed
by ``parse_artifacts``; the runner then validates files with visual_check just
like batch downloads. Every cleanup step (cancel session, delete notebook) is
best effort and no URL/token is ever printed.
"""

import base64
import json
import os
import re
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import kaggle_cli as kc  # noqa: E402

SESSION_READY_TIMEOUT = 180
SESSION_EXEC_TIMEOUT = 900
ARTIFACT_CHUNK = 60000

BEGIN_RE = re.compile(r"ARTGEN_FILE_BEGIN name=(\S+) size=(\d+)")
END_RE = re.compile(r"ARTGEN_FILE_END name=(\S+)")
CHUNK_PREFIX = "ARTGEN_FILE_CHUNK "


def _env_int(name, default, minimum=1):
    raw = str(os.environ.get(name) or "").strip()
    if raw.isdigit() and int(raw) >= minimum:
        return int(raw)
    return default


def sdk_client(username=None, password=None):
    """Authenticated kagglesdk client (legacy key auth; api_token=None)."""
    from kaggle.api.kaggle_api_extended import KaggleApi

    user = (username if username is not None
            else os.environ.get("KAGGLE_USERNAME", "")).strip()
    key = (password if password is not None
           else os.environ.get("KAGGLE_KEY", "")).strip()
    return KaggleApi.build_kaggle_client_with_params(
        args=[], username=user, password=key, api_token=None)


def notebook_json(code):
    """A minimal one-cell notebook for QUICK_SAVE interactive sessions."""
    lines = str(code or "").splitlines(True) or [""]
    return json.dumps({
        "cells": [{
            "cell_type": "code",
            "execution_count": None,
            "metadata": {},
            "outputs": [],
            "source": lines,
        }],
        "metadata": {
            "kernelspec": {
                "display_name": "Python 3", "language": "python",
                "name": "python3",
            },
            "language_info": {"name": "python"},
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }, indent=1)


class JupyterChannel:
    """Minimal Jupyter Server API client (kernel websocket execute)."""

    def __init__(self, url):
        from urllib.parse import urlsplit

        parts = urlsplit(url)
        base = "%s://%s%s" % (parts.scheme, parts.netloc, parts.path)
        self.base = base.rstrip("/")
        self.query = parts.query
        self.kernel_id = ""
        self.ws = None
        self.session = uuid.uuid4().hex

    def _url(self, path, websocket=False):
        base = self.base
        if websocket:
            if base.startswith("https://"):
                base = "wss://" + base[len("https://"):]
            elif base.startswith("http://"):
                base = "ws://" + base[len("http://"):]
        return base + path + (("?" + self.query) if self.query else "")

    def start(self):
        import requests
        import websocket

        r = requests.post(self._url("/api/kernels"), json={}, timeout=30)
        r.raise_for_status()
        self.kernel_id = str(r.json()["id"])
        self.ws = websocket.create_connection(
            self._url("/api/kernels/%s/channels" % self.kernel_id,
                      websocket=True),
            timeout=90)

    def execute(self, code, timeout=None):
        deadline = time.time() + (timeout if timeout else SESSION_EXEC_TIMEOUT)
        msg_id = uuid.uuid4().hex
        header = {
            "msg_id": msg_id, "username": "artgen", "session": self.session,
            "msg_type": "execute_request", "version": "5.3",
        }
        content = {
            "code": code, "silent": False, "store_history": False,
            "user_expressions": {}, "allow_stdin": False,
        }
        self.ws.send(json.dumps({
            "header": header, "parent_header": {}, "metadata": {},
            "content": content, "channel": "shell",
        }))
        out = []
        ok = True
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                out.append("\nKAGGLE_SESSION_EXEC_TIMEOUT\n")
                return False, "".join(out)
            try:
                self.ws.settimeout(max(1.0, min(remaining, 30.0)))
                raw = self.ws.recv()
            except Exception as exc:
                if time.time() >= deadline:
                    out.append("\nKAGGLE_SESSION_EXEC_TIMEOUT\n")
                    return False, "".join(out)
                # A short socket timeout while the kernel is busy is benign.
                if "timed out" in str(exc).lower() or "timeout" in type(exc).__name__.lower():
                    continue
                return False, "".join(out) + "\nKAGGLE_SESSION_WS_ERROR"
            if not raw:
                if time.time() >= deadline:
                    return False, "".join(out)
                continue
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if msg.get("parent_header", {}).get("msg_id") != msg_id:
                continue
            kind = msg.get("msg_type")
            body = msg.get("content", {})
            if kind == "stream":
                out.append(str(body.get("text", "")))
            elif kind in ("execute_result", "display_data"):
                out.append(str(body.get("data", {}).get("text/plain", "")) + "\n")
            elif kind == "error":
                ok = False
                out.append("%s: %s\n" % (body.get("ename"), body.get("evalue")))
            elif kind == "status" and body.get("execution_state") == "idle":
                return ok, "".join(out)

    def close(self):
        try:
            if self.ws is not None:
                self.ws.close()
        except Exception:
            pass


def emit_artifact_footer(work_dir, patterns, chunk=ARTIFACT_CHUNK):
    """Kernel code fragment that prints matched files as base64 chunk markers."""
    patterns = tuple(str(p) for p in (patterns or ()))
    return (
        "\n# artgen interactive artifact transfer (base64 chunk markers)\n"
        "import base64 as _artgen_b64, glob as _artgen_glob, os as _artgen_os\n"
        "for _pat in %r:\n"
        "    for _fp in sorted(set(_artgen_glob.glob(_artgen_os.path.join(%r, _pat)))):\n"
        "        try:\n"
        "            _data = open(_fp, 'rb').read()\n"
        "            if not _data:\n"
        "                continue\n"
        "            _name = _artgen_os.path.basename(_fp)\n"
        "            print('ARTGEN_FILE_BEGIN name=%%s size=%%d' %% (_name, len(_data)), flush=True)\n"
        "            _enc = _artgen_b64.b64encode(_data).decode('ascii')\n"
        "            for _i in range(0, len(_enc), %d):\n"
        "                print('ARTGEN_FILE_CHUNK ' + _enc[_i:_i+%d], flush=True)\n"
        "            print('ARTGEN_FILE_END name=%%s' %% _name, flush=True)\n"
        "            print('ARTGEN_FILE_OK name=%%s bytes=%%d' %% (_name, len(_data)), flush=True)\n"
        "        except Exception as _exc:\n"
        "            print('ARTGEN_FILE_WARN name=%%s err=%%s' %% (_artgen_os.path.basename(_fp), str(_exc)[:120]), flush=True)\n"
        % (patterns, str(work_dir), int(chunk), int(chunk))
    )


def parse_artifacts(output):
    """Parse base64 chunk markers from interactive session stdout."""
    files = {}
    current = None
    expected = 0
    chunks = []
    for raw in (output or "").splitlines():
        line = raw.strip()
        m = BEGIN_RE.search(line)
        if m:
            current = m.group(1)
            expected = int(m.group(2) or 0)
            chunks = []
            continue
        if current is None:
            continue
        if line.startswith(CHUNK_PREFIX):
            chunks.append(line[len(CHUNK_PREFIX):].strip())
            continue
        m = END_RE.search(line)
        if m and m.group(1) == current:
            try:
                data = base64.b64decode("".join(chunks))
            except Exception:
                data = b""
            if data and (not expected or len(data) == expected):
                files[current] = data
            current = None
            expected = 0
            chunks = []
    return files


def write_artifacts(files, out_dir):
    """Write validated-name artifacts into out_dir; returns written paths."""
    written = []
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError:
        return written
    for name, data in (files or {}).items():
        safe = os.path.basename(str(name or ""))
        if not safe or safe != name or ".." in safe or "/" in safe or "\\" in safe:
            continue
        path = os.path.join(out_dir, safe)
        try:
            with open(path, "wb") as fh:
                fh.write(data)
            written.append(path)
        except OSError:
            continue
    return written


def _session_id(op):
    meta = getattr(op, "metadata", None) or {}
    try:
        if isinstance(meta, dict):
            return int(meta.get("kernelSessionId") or 0)
        return int(getattr(meta, "kernelSessionId", 0) or 0)
    except Exception:
        return 0


def _jupyter_url(resp):
    if isinstance(resp, dict):
        return str(resp.get("jupyterUrl") or "")
    try:
        return str(dict(resp).get("jupyterUrl") or "")
    except Exception:
        return str(getattr(resp, "jupyterUrl", "") or "")


def run_interactive(code, slug, label="KAGGLE_SESSION",
                    ready_timeout=None, exec_timeout=None):
    """Run ``code`` inside an interactive T4 notebook session.

    Returns ``(ok, output)``. Never raises, never logs URLs/tokens. The
    notebook kernel and interactive session are always cleaned up after use.
    """
    ready_budget = int(ready_timeout or _env_int(
        "KAGGLE_SESSION_READY_TIMEOUT", SESSION_READY_TIMEOUT, minimum=10))
    exec_budget = int(exec_timeout or _env_int(
        "KAGGLE_SESSION_EXEC_TIMEOUT", SESSION_EXEC_TIMEOUT, minimum=30))
    short = slug.split("/")[-1]
    sid = 0
    jupyter = None
    try:
        from kagglesdk.kernels.types.kernels_api_service import (
            ApiCancelKernelSessionRequest,
            ApiCreateKernelSessionRequest,
            ApiSaveKernelRequest,
        )
        from kagglesdk.kernels.types.kernels_enums import KernelExecutionType
        from kagglesdk.common.types.operations_service import GetOperationRequest

        with sdk_client() as sdk:
            k = sdk.kernels.kernels_api_client
            save = ApiSaveKernelRequest()
            save.slug = slug
            save.new_title = short
            save.text = notebook_json(code)
            save.language = "python"
            save.kernel_type = "notebook"
            save.is_private = True
            save.kernel_execution_type = KernelExecutionType.QUICK_SAVE
            sr = k.save_kernel(save)
            if getattr(sr, "error", "") or "":
                print("%s_SAVE=REFUSED" % label, flush=True)
                return False, ""
            print("%s_SAVE=OK" % label, flush=True)

            req = ApiCreateKernelSessionRequest()
            req.slug = slug
            req.language = "python"
            req.kernel_type = "notebook"
            req.enable_internet = True
            req.machine_shape = "NvidiaTeslaT4"
            try:
                op = k.create_kernel_session(req)
            except Exception as exc:
                print("%s_CREATE=FAIL %s" % (
                    label, " ".join(kc.mask(str(exc)).split())[:160]),
                    flush=True)
                return False, ""
            if getattr(op, "error", None):
                print("%s_CREATE=REFUSED %s" % (
                    label, " ".join(kc.mask(str(op.error)).split())[:160]),
                    flush=True)
                return False, ""
            sid = _session_id(op)
            print("%s_CREATE=OK" % label, flush=True)

            deadline = time.time() + ready_budget
            jurl = ""
            while time.time() < deadline:
                go = GetOperationRequest()
                go.name = str(op.name)
                g = sdk.common.operations_client.get_operation(go)
                if g.done:
                    if getattr(g, "error", None):
                        print("%s_STATE=ERROR %s" % (
                            label, " ".join(kc.mask(str(g.error)).split())[:160]),
                            flush=True)
                        return False, ""
                    jurl = _jupyter_url(g.response or {})
                    print("%s_STATE=READY elapsed=%ds" % (
                        label, int(ready_budget - max(0, deadline - time.time()))),
                        flush=True)
                    break
                print("%s_STATE=WAITING elapsed=%ds" % (
                    label, int(ready_budget - max(0, deadline - time.time()))),
                    flush=True)
                time.sleep(5)
            else:
                print("%s_STATE=TIMEOUT waited=%ds" % (label, ready_budget),
                      flush=True)
                return False, ""
            if not jurl:
                print("%s_EXEC=FAIL no_jupyter_url" % label, flush=True)
                return False, ""

            jupyter = JupyterChannel(jurl)
            try:
                jupyter.start()
                exec_ok, output = jupyter.execute(code, timeout=exec_budget)
            except Exception as exc:
                print("%s_EXEC=FAIL %s" % (
                    label, " ".join(kc.mask(str(exc)).split())[:160]),
                    flush=True)
                return False, ""
            finally:
                jupyter.close()

            print("%s_EXEC=%s ok=%s output_bytes=%d" % (
                label, "OK" if exec_ok else "FAIL",
                1 if exec_ok else 0, len(output or "")), flush=True)
            return bool(exec_ok), output or ""
    except Exception as exc:  # noqa: BLE001 - interactive fallback is best effort
        print("%s_UNAVAILABLE %s" % (
            label, " ".join(kc.mask(str(exc)).split())[:160]), flush=True)
        return False, ""
    finally:
        if sid:
            try:
                from kagglesdk.kernels.types.kernels_api_service import (
                    ApiCancelKernelSessionRequest,
                )
                with sdk_client() as sdk2:
                    cancel = ApiCancelKernelSessionRequest()
                    cancel.kernel_session_id = sid
                    sdk2.kernels.kernels_api_client.cancel_kernel_session(cancel)
                print("%s_CANCELLED=OK" % label, flush=True)
            except Exception:
                print("%s_CANCELLED=FAIL" % label, flush=True)
        if kc.delete_kernel(slug, timeout=45):
            print("%s_CLEANED %s" % (label, short[:46]), flush=True)
