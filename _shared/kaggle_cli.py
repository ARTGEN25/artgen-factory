"""_shared/kaggle_cli.py - version-tolerant wrapper around the Kaggle CLI.

Why this exists
---------------
The helpers used to install `kaggle<2` (last 1.x is 1.8.4) and call
`kaggle kernels logs` / `kaggle quota`. Neither subcommand exists in 1.8.4, and
1.8.4 also prints a *broken* version warning whose f-string was only applied to
the first literal, so every CLI output was prefixed with:

    Warning: Looks like you're using an outdated `kaggle`` version
    (installed: {current_version}), please consider upgrading to the latest
    version ({latest_version_str})

The literal `{current_version}` then leaked into status parsing and the log
tail. Kaggle CLI 2.x (2.2.5 today) fixes the warning and adds `kernels logs`
and `quota`; the workflows now pin `kaggle==2.2.5`.

This module keeps the parsers honest regardless of which CLI a runner has:
noise lines are stripped before anything is parsed or printed, status is read
from the explicit `has status "KernelWorkerStatus.X"` token instead of loose
substring matches, `kernels logs` degrades to an empty string on old CLIs, and
stale-kernel cleanup asks `kernels status` per candidate because the CSV list
schema has no status column in either 1.x or 2.x.
"""

import csv
import io
import os
import re
import subprocess
import time

# The exact pin both workflows install; kept here so the test suite can assert
# the workflows and this module agree.
KAGGLE_PIN = "kaggle==2.2.5"

# Printed by the CLI itself on every call when a newer release exists.
CLI_NOISE_MARKERS = (
    "outdated `kaggle`",
    "outdated `kaggle``",
    "consider upgrading to the latest version",
    "{current_version}",
    "{latest_version_str}",
)

STATUS_RE = re.compile(r'has status "KernelWorkerStatus\.([A-Z_]+)"')
FAILURE_RE = re.compile(r'Failure message:\s*"(.*)"')
VERSION_RE = re.compile(r"(\d+\.\d+\.\d+)")

class _Result:
    __slots__ = ("args", "returncode", "stdout", "stderr")

    def __init__(self, args, returncode, stdout, stderr):
        self.args = args
        self.returncode = returncode
        self.stdout = stdout or ""
        self.stderr = stderr or ""

    @property
    def text(self):
        return self.stdout + "\n" + self.stderr

    def __repr__(self):
        return "Result(rc=%s, stdout=%r, stderr=%r)" % (
            self.returncode, self.stdout[:120], self.stderr[:120])


def is_noise(line):
    """True for the CLI's outdated-version warning, in old and new formats."""
    low = (line or "").lower()
    return any(mark in low for mark in CLI_NOISE_MARKERS)


def strip_noise(text):
    """Drop noise lines; keep the rest byte-for-byte."""
    if not text:
        return ""
    kept = [ln for ln in text.splitlines() if not is_noise(ln)]
    return "\n".join(kept).strip()


def mask(text, username=None):
    """Remove the account name from anything that could be printed."""
    out = text or ""
    user = (username if username is not None else os.environ.get("KAGGLE_USERNAME", "")).strip()
    if user:
        out = out.replace(user + "/", "***/").replace(user, "***")
    return out


def run(args, timeout=45, env=None):
    """Run the kaggle CLI with a hard timeout (never hangs the job)."""
    try:
        proc = subprocess.run(
            ["kaggle"] + list(args),
            capture_output=True, text=True, timeout=timeout, env=env,
        )
        return _Result(args, proc.returncode, proc.stdout, proc.stderr)
    except FileNotFoundError:
        return _Result(args, 127, "", "kaggle CLI not installed")
    except subprocess.TimeoutExpired:
        return _Result(args, 124, "", "timeout after %ss" % timeout)


def cli_version(timeout=20):
    """Installed CLI version string ('2.2.5') or '' when unavailable."""
    p = run(["--version"], timeout=timeout)
    text = strip_noise(p.text)
    m = VERSION_RE.search(text)
    return m.group(1) if m else ""


def parse_status(text):
    """(STATE, detail) from `kaggle kernels status` output.

    STATE is one of COMPLETE, RUNNING, QUEUED, ERROR, CANCEL, UNKNOWN.
    Reads the explicit KernelWorkerStatus token; substring fallbacks only run
    when an old CLI has no such token, and only on noise-free text.
    """
    cleaned = strip_noise(text)
    m = STATUS_RE.search(cleaned)
    raw = m.group(1) if m else ""
    if raw:
        if raw == "COMPLETE":
            state = "COMPLETE"
        elif raw.startswith("CANCEL"):
            state = "CANCEL"
        elif "ERROR" in raw or "FAIL" in raw:
            state = "ERROR"
        elif raw == "RUNNING":
            state = "RUNNING"
        elif raw in ("QUEUED", "PENDING", "NEW_SCRIPT"):
            state = "QUEUED"
        else:
            state = "UNKNOWN"
        return state, raw
    low = cleaned.lower()
    for word, state in (("complete", "COMPLETE"), ("cancel", "CANCEL"),
                        ("error", "ERROR"), ("failed", "ERROR"),
                        ("running", "RUNNING"), ("queued", "QUEUED")):
        if word in low:
            return state, word
    return "UNKNOWN", ""


def failure_message(text, username=None):
    """The kernel's Failure message when the CLI prints one, else ''."""
    m = FAILURE_RE.search(strip_noise(text))
    return mask(m.group(1), username)[:200] if m else ""


def kernel_status(ref, timeout=45):
    """(STATE, cleaned_raw_text) for one kernel ref."""
    p = run(["kernels", "status", ref], timeout=timeout)
    cleaned = strip_noise(p.text)
    if p.returncode != 0 and not cleaned:
        return "UNKNOWN", mask((p.stderr or p.stdout or "").strip())[:200]
    state, _raw = parse_status(cleaned)
    detail = mask(" ".join(cleaned.split()))[:300]
    fail = failure_message(cleaned)
    if fail:
        detail = (detail + " | failure=" + fail)[:360]
    return state, detail


def list_my_kernels(limit=50, timeout=60):
    """Rows from `kaggle kernels list -m -v` as dicts with ref/last_run.

    The CSV columns in 1.8.4 and 2.2.5 are ref,title,author,lastRunTime,
    totalVotes - there is no status column, so callers must probe status.
    """
    p = run(["kernels", "list", "-m", "--page-size", str(int(limit)), "-v"], timeout=timeout)
    if p.returncode != 0:
        return []
    text = strip_noise(p.stdout)
    if not text:
        return []
    rows = []
    try:
        reader = csv.DictReader(io.StringIO(text))
        fields = {name.lower(): name for name in (reader.fieldnames or [])}

        def pick(*keys):
            for key in keys:
                for low, real in fields.items():
                    if key in low:
                        return real
            return None

        ref_col = pick("ref")
        run_col = pick("lastrun", "last_run")
        if not ref_col:
            return []
        for row in reader:
            ref = str(row.get(ref_col) or "").strip()
            if not ref:
                continue
            rows.append({
                "ref": ref,
                "last_run": str(row.get(run_col) or "").strip()[:19] if run_col else "",
            })
            if len(rows) >= int(limit):
                break
    except Exception:  # noqa: BLE001 - malformed CSV is never fatal
        return rows
    return rows


def queued_stale_refs(current_ref, marker="artgen", max_probe=6, timeout=30,
                      on_probe=None):
    """Kernel refs we own that are still QUEUED (excluding current_ref).

    Probes at most `max_probe` candidates: a kernel stuck in QUEUED holds the
    account's only GPU slot, so deleting it is what unblocks the next run.
    RUNNING kernels are never touched. `on_probe(short_ref, state)` is an
    optional diagnostic hook (it must not print the account name).
    """
    out = []
    probes = 0
    for row in list_my_kernels(limit=50):
        ref = row["ref"]
        if not ref or ref == current_ref or marker not in ref:
            continue
        if probes >= max_probe:
            break
        probes += 1
        state, _detail = kernel_status(ref, timeout=timeout)
        if on_probe is not None:
            on_probe(ref.split("/")[-1][:46], state)
        if state == "QUEUED":
            out.append(ref)
    return out


def delete_kernel(ref, timeout=45):
    p = run(["kernels", "delete", ref, "--yes"], timeout=timeout)
    return p.returncode == 0


def kernel_logs(ref, timeout=90, tail=0):
    """Kernel log text; '' when the CLI has no `kernels logs` (1.x)."""
    p = run(["kernels", "logs", ref], timeout=timeout)
    if p.returncode != 0:
        # 1.x: "invalid choice: 'logs'"; 2.x on a dead kernel: HTTP error.
        return ""
    text = strip_noise(p.text)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    lines = [ln for ln in lines if ln not in ("stdout:", "stderr:", "---")]
    if tail and tail > 0:
        lines = lines[-int(tail):]
    return mask("\n".join(lines))


def quota_lines(timeout=45):
    """`kaggle quota -v` rows (CSV) as printable strings; [] if unsupported."""
    p = run(["quota", "-v"], timeout=timeout)
    if p.returncode != 0:
        return []
    text = strip_noise(p.stdout)
    if not text:
        return []
    return [mask(ln.strip())[:180] for ln in text.splitlines() if ln.strip()]


def wait_for(slug, queue_wait, run_wait, poll=15, timeout=45, on_beat=None,
             clock=time.time, sleep=time.sleep):
    """Poll until COMPLETE/ERROR or the queue/run budget expires.

    Returns (state, last_detail) where state is COMPLETE | ERROR | CANCEL |
    TIMEOUT_QUEUE | TIMEOUT_RUN | UNKNOWN. TIMEOUT_QUEUE and TIMEOUT_RUN are
    distinct on purpose: a queue timeout is account capacity, a run timeout is
    the kernel itself.
    """
    started = clock()
    running_at = 0.0
    next_beat = 0.0
    state = "TIMEOUT_QUEUE"
    last = ""
    while True:
        state_raw, detail = kernel_status(slug, timeout=timeout)
        now = clock()
        last = detail
        if on_beat is not None and now >= next_beat:
            on_beat(int(now - started), detail)
            next_beat = now + 60
        if state_raw == "COMPLETE":
            return "COMPLETE", last
        if state_raw in ("ERROR", "CANCEL"):
            return state_raw, last
        if state_raw == "RUNNING" and not running_at:
            running_at = now
        if running_at:
            if now - running_at > run_wait:
                return "TIMEOUT_RUN", last
        elif now - started > queue_wait:
            return "TIMEOUT_QUEUE", last
        sleep(poll)
