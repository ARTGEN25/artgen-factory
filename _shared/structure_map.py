#!/usr/bin/env python3
"""_shared/structure_map.py — deterministic static structure map (Batch B2).

Produces <work_dir>/STRUCTURE_MAP.md (<= 6000 chars) in well under a second
using only the Python standard library. It gives the Architect and Builder a
compact, accurate view of an incrementally restored project without dumping
source files:

  * tree (minus node_modules/.git/dist and other generated noise)
  * exports / routes / classes / functions per source file
  * package.json scripts
  * artgen.run.json preview contract

Usage:
    python3 _shared/structure_map.py <work_dir> [--max-chars 6000]

Exit is always 0: a map hiccup must never fail a build.
"""

import argparse
import json
import os
import re
import sys

MAX_CHARS = 6000
MAX_TREE_ENTRIES = 160
MAX_CODE_FILES = 120
MAX_ITEMS_PER_FILE = 14
MAX_FILE_BYTES = 160 * 1024
MAX_DEPTH = 5

PRUNE_DIRS = {
    "node_modules", ".git", "dist", ".venv", "venv", "__pycache__",
    ".gradle", ".pytest_cache", ".next", ".cache", "coverage", ".idea",
}

JS_EXT = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")
PY_EXT = (".py",)
KT_EXT = (".kt",)

_RE_EXPORT_DECL = re.compile(
    r"^\s*export\s+(?:default\s+)?(?:async\s+)?(?:function|class|const|let|var)\s+([A-Za-z_$][\w$]*)",
    re.M)
_RE_EXPORT_LIST = re.compile(r"^\s*export\s*\{([^}]+)\}", re.M)
_RE_CJS = re.compile(r"^\s*(?:module\.)?exports\.([A-Za-z_$][\w$]*)\s*=", re.M)
_RE_JS_CLASS = re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)", re.M)
_RE_JS_FN = re.compile(r"^\s*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(", re.M)
_RE_JS_ROUTE = re.compile(
    r"\b(?:app|router|server)\.(get|post|put|delete|patch|use)\(\s*['\"`]([^'\"`]+)", re.I)
_RE_PY_CLASS = re.compile(r"^\s*class\s+([A-Za-z_]\w*)", re.M)
_RE_PY_DEF = re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(", re.M)
_RE_PY_ROUTE = re.compile(
    r"^\s*@\w+(?:\.\w+)*\.(get|post|put|delete|patch|route)\(\s*['\"]([^'\"]+)", re.M | re.I)
_RE_KT_DECL = re.compile(r"^\s*(?:data\s+|sealed\s+|abstract\s+|open\s+)?(?:class|object|interface|fun)\s+([A-Za-z_]\w*)", re.M)


def _uniq(seq, cap=None):
    out = []
    seen = set()
    for item in seq:
        if not item or item in seen:
            continue
        seen.add(item)
        out.append(item)
        if cap and len(out) >= cap:
            break
    return out


def _read_text(path):
    try:
        if os.path.getsize(path) > MAX_FILE_BYTES:
            with open(path, "rb") as fh:
                raw = fh.read(MAX_FILE_BYTES)
        else:
            with open(path, "rb") as fh:
                raw = fh.read()
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return ""


def collect_tree(work_dir):
    entries = []
    truncated = False
    for root, dirs, files in os.walk(work_dir, topdown=True):
        dirs[:] = sorted(d for d in dirs if d not in PRUNE_DIRS)
        rel_root = os.path.relpath(root, work_dir)
        depth = 0 if rel_root == "." else rel_root.count(os.sep) + 1
        if depth >= MAX_DEPTH:
            dirs[:] = []
        names = sorted(dirs) + sorted(files)
        for name in names:
            if name in (".DS_Store", "STRUCTURE_MAP.md"):
                continue
            rel = name if rel_root == "." else os.path.join(rel_root, name)
            rel = rel.replace(os.sep, "/")
            is_dir = os.path.isdir(os.path.join(root, name))
            entries.append(rel + ("/" if is_dir else ""))
            if len(entries) >= MAX_TREE_ENTRIES:
                truncated = True
                break
        if truncated:
            break
    return entries, truncated


def summarize_js(text):
    exports = _uniq(_RE_EXPORT_DECL.findall(text))
    for group in _RE_EXPORT_LIST.findall(text):
        for part in group.split(","):
            part = part.strip()
            if not part:
                continue
            if " as " in part:
                part = part.split(" as ", 1)[1].strip()
            if re.match(r"^[A-Za-z_$][\w$]*$", part):
                exports.append(part)
    exports.extend(_RE_CJS.findall(text))
    classes = _uniq(_RE_JS_CLASS.findall(text))
    functions = _uniq(_RE_JS_FN.findall(text))
    routes = _uniq(["%s %s" % (m[0].upper(), m[1]) for m in _RE_JS_ROUTE.findall(text)])
    return exports, routes, classes, functions


def summarize_py(text):
    exports = []
    classes = _uniq(_RE_PY_CLASS.findall(text))
    functions = _uniq(_RE_PY_DEF.findall(text))
    routes = _uniq(["%s %s" % (m[0].upper(), m[1]) for m in _RE_PY_ROUTE.findall(text)])
    return exports, routes, classes, functions


def summarize_kt(text):
    decls = _uniq(_RE_KT_DECL.findall(text))
    classes = [d for d in decls]
    functions = []
    return [], [], classes, functions


def collect_code(work_dir):
    out = []
    count = 0
    for root, dirs, files in os.walk(work_dir, topdown=True):
        dirs[:] = sorted(d for d in dirs if d not in PRUNE_DIRS)
        rel_root = os.path.relpath(root, work_dir)
        if rel_root != "." and rel_root.count(os.sep) + 1 >= MAX_DEPTH:
            dirs[:] = []
        for name in sorted(files):
            lower = name.lower()
            if lower.endswith(JS_EXT):
                kind = "js"
            elif lower.endswith(PY_EXT):
                kind = "py"
            elif lower.endswith(KT_EXT):
                kind = "kt"
            else:
                continue
            if name.startswith("."):
                continue
            if count >= MAX_CODE_FILES:
                return out
            path = os.path.join(root, name)
            text = _read_text(path)
            rel = os.path.relpath(path, work_dir).replace(os.sep, "/")
            if kind == "js":
                exports, routes, classes, functions = summarize_js(text)
            elif kind == "py":
                exports, routes, classes, functions = summarize_py(text)
            else:
                exports, routes, classes, functions = summarize_kt(text)
            exports = exports[:MAX_ITEMS_PER_FILE]
            routes = routes[:MAX_ITEMS_PER_FILE]
            classes = classes[:MAX_ITEMS_PER_FILE]
            functions = [f for f in functions if f not in classes][:MAX_ITEMS_PER_FILE]
            if not (exports or routes or classes or functions):
                continue
            out.append((rel, exports, routes, classes, functions))
            count += 1
    return out


def render(work_dir, max_chars=MAX_CHARS):
    work_dir = os.path.abspath(work_dir)
    lines = ["# Static Structure Map", "",
             "Project: `%s` (generated read-only for this run)" % os.path.basename(work_dir), ""]

    lines.append("## Tree (excluding node_modules/.git/dist)")
    tree, more = collect_tree(work_dir)
    if tree:
        lines.append("```")
        lines.extend(tree)
        if more:
            lines.append("... (more files omitted)")
        lines.append("```")
    else:
        lines.append("_(empty)_")
    lines.append("")

    code = collect_code(work_dir)
    lines.append("## Exports / routes / classes / functions")
    if code:
        for rel, exports, routes, classes, functions in code:
            parts = []
            if exports:
                parts.append("exports: " + ", ".join(exports))
            if routes:
                parts.append("routes: " + ", ".join(routes))
            if classes:
                parts.append("classes: " + ", ".join(classes))
            if functions:
                parts.append("functions: " + ", ".join(functions))
            lines.append("- `%s`: %s" % (rel, "; ".join(parts)))
    else:
        lines.append("_(no recognized source declarations)_")
    lines.append("")

    pkg_path = os.path.join(work_dir, "package.json")
    lines.append("## package.json scripts")
    if os.path.isfile(pkg_path):
        try:
            pkg = json.loads(_read_text(pkg_path) or "{}")
            scripts = pkg.get("scripts") if isinstance(pkg, dict) else None
            if isinstance(scripts, dict) and scripts:
                for key in sorted(scripts):
                    val = str(scripts[key]).replace("`", "'")
                    lines.append("- `%s`: `%s`" % (key, val[:120]))
            else:
                lines.append("- _(no scripts)_")
        except Exception:
            lines.append("- _(package.json unreadable)_")
    else:
        lines.append("- _(no package.json)_")
    lines.append("")

    run_path = os.path.join(work_dir, "artgen.run.json")
    lines.append("## artgen.run.json contract")
    if os.path.isfile(run_path):
        try:
            spec = json.loads(_read_text(run_path) or "{}")
            lines.append("```json")
            lines.append(json.dumps(spec, indent=2, sort_keys=True)[:1200])
            lines.append("```")
        except Exception:
            lines.append("_(artgen.run.json unreadable)_")
    else:
        lines.append("_(not present yet)_")

    text = "\n".join(lines).rstrip() + "\n"
    if len(text) > max_chars:
        marker = "\n_(truncated)_\n"
        text = text[:max(0, max_chars - len(marker))].rstrip() + marker
    return text[:max_chars]


def main(argv=None):
    ap = argparse.ArgumentParser(description="write a static STRUCTURE_MAP.md")
    ap.add_argument("work_dir")
    ap.add_argument("--out", default="")
    ap.add_argument("--max-chars", type=int, default=MAX_CHARS)
    args = ap.parse_args(argv)

    work_dir = os.path.abspath(args.work_dir)
    out_path = args.out or os.path.join(work_dir, "STRUCTURE_MAP.md")
    try:
        text = render(work_dir, max_chars=max(500, min(args.max_chars, MAX_CHARS)))
        with open(out_path, "w", encoding="utf-8") as fh:
            fh.write(text)
        print("STRUCTURE_MAP: %s (%d chars)" % (out_path, len(text)))
    except Exception as exc:
        print("STRUCTURE_MAP: skipped (%s)" % str(exc)[:120])
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("STRUCTURE_MAP: skipped (%s)" % str(exc)[:120])
        sys.exit(0)
