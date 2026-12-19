#!/usr/bin/env python3
"""_shared/learn_select.py — relevance-ranked memory selector (Batch B2).

The old pipeline piped `head -c 12000 mistakes_fixed.md` into every prompt,
which meant the oldest lessons won and newer task-type lessons were cut off.
This selector reads tagged lesson lines:

    [type:<task_type>] [code:<CODE>] lesson text ...

and picks the most relevant lines for the current task type / skill, breaking
ties by recency (later lines in the file are newer), under a strict byte cap.

Usage:
    python3 _shared/learn_select.py <mistakes_file> <task_type> [--max-bytes 8000]

Output: selected lines on stdout (UTF-8, <= max-bytes). Exit 0 even when the
file is missing or empty — memory is best-effort.
"""

import argparse
import re
import sys

DEFAULT_MAX_BYTES = 8000
_RE_TYPE = re.compile(r"\[type:([^\]]+)\]", re.I)
_RE_CODE = re.compile(r"\[code:([^\]]+)\]", re.I)
_RE_SKILL = re.compile(r"\[skill:([^\]]+)\]", re.I)
_RE_DOMAIN = re.compile(r"\[domain:([^\]]+)\]", re.I)


def _norm(value):
    return re.sub(r"[^a-z0-9_]+", "_", str(value or "").strip().lower()).strip("_")


def score_line(line, line_no, total, task_type, domain="builder"):
    """Higher is better. Relevance first, recency second."""
    want = _norm(task_type) or "generic"
    type_match = _RE_TYPE.search(line)
    line_type = _norm(type_match.group(1)) if type_match else ""
    skill_match = _RE_SKILL.search(line)
    line_skill = _norm(skill_match.group(1)) if skill_match else ""
    domain_match = _RE_DOMAIN.search(line)
    line_domain = _norm(domain_match.group(1)) if domain_match else ""

    score = 0.0
    if line_domain:
        if line_domain == _norm(domain):
            score += 30.0
        else:
            score -= 30.0
    if line_type:
        if line_type == want:
            score += 100.0
        elif line_type in ("generic", "all", "any"):
            score += 40.0
        elif want and (want in line_type or line_type in want):
            score += 65.0
        else:
            score += 5.0
    else:
        # Untagged legacy lesson: generic relevance, slightly below an
        # explicitly generic tagged lesson.
        score += 35.0

    if line_skill:
        if line_skill == want:
            score += 50.0
        elif line_skill in ("generic", "all", "any"):
            score += 15.0
        elif want and (want in line_skill or line_skill in want):
            score += 30.0

    # Small deterministic code signal (tagged lessons carry a failure code).
    if _RE_CODE.search(line):
        score += 1.0

    # Recency: later lines in the file are newer. Bounded so a brand-new
    # off-topic lesson can never outrank an on-topic lesson.
    if total > 1:
        score += 20.0 * (float(line_no) / float(total - 1))
    return score


def select_lines(text, task_type, max_bytes=DEFAULT_MAX_BYTES, domain="builder"):
    raw_lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    if not raw_lines:
        return []
    domains = [_norm((_RE_DOMAIN.search(ln).group(1) if _RE_DOMAIN.search(ln) else ""))
               for ln in raw_lines]
    if _norm(domain) == "video":
        video_lines = [ln for ln, d in zip(raw_lines, domains) if d == "video"]
        if video_lines:
            raw_lines = video_lines
            domains = ["video"] * len(raw_lines)
    else:
        builder_lines = [ln for ln, d in zip(raw_lines, domains) if d != "video"]
        if builder_lines:
            raw_lines = builder_lines
            domains = [d for d in domains if d != "video"]
    total = len(raw_lines)
    scored = []
    for idx, line in enumerate(raw_lines):
        scored.append((score_line(line, idx, total, task_type, domain=domain), idx, line))
    # Highest score first; ties prefer the newer line.
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)

    out = []
    used = 0
    seen = set()
    budget = max(64, int(max_bytes or DEFAULT_MAX_BYTES))
    for _score, _idx, line in scored:
        if line in seen:
            continue
        raw = (line + "\n").encode("utf-8")
        if used + len(raw) > budget:
            if not out:
                # Never return nothing when a line exists: fit a trimmed first
                # lesson inside the budget.
                cut = line.encode("utf-8")[:max(0, budget - 1)].decode("utf-8", errors="ignore")
                if cut.strip():
                    out.append(cut)
            continue
        seen.add(line)
        out.append(line)
        used += len(raw)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="relevance-ranked lesson selector")
    ap.add_argument("mistakes_file")
    ap.add_argument("task_type", nargs="?", default="generic")
    ap.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    ap.add_argument("--domain", choices=["builder", "video"], default="builder",
                    help="select lessons for the builder (default) or video domain")
    args = ap.parse_args(argv)

    try:
        with open(args.mistakes_file, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return 0

    lines = select_lines(text, args.task_type, args.max_bytes, domain=args.domain)
    for line in lines:
        sys.stdout.write(line + "\n")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit(0)
