#!/usr/bin/env python3
"""_shared/qa_verify.py — Playwright gate for every PRODUCT_BUILD artifact.

Checks a live URL on desktop (1280x800) and mobile (390x844):

  * HTTP status < 400
  * zero console.error entries
  * zero uncaught pageerror events
  * visible text longer than 40 characters
  * with --expect-canvas: a <canvas> at least 100x100 with a live WebGL context

Writes qa_desktop.png, qa_mobile.png and qa_report.json into --out-dir, prints a
single JSON summary, and exits non-zero when any assertion fails.

usage:
  qa_verify.py --url http://127.0.0.1:3000 --out-dir /tmp/x [--expect-canvas]

Env: PLAYWRIGHT_BROWSERS_PATH (optional, set by CI cache).
"""

import argparse
import json
import os
import sys
import time

DESKTOP = {"width": 1280, "height": 800}
MOBILE = {"width": 390, "height": 844}

LAUNCH_ARGS = [
    "--use-gl=angle",
    "--use-angle=swiftshader",
    "--enable-webgl",
    "--ignore-gpu-blocklist",
    "--no-sandbox",
    "--disable-dev-shm-usage",
]

MIN_TEXT = 40


def _canvas_probe(page):
    """Return canvas facts without disturbing the page's existing context."""
    return page.evaluate(
        """() => {
            const out = {count: 0, sized: 0, webgl: 0, visible: 0, details: []};
            const canvases = Array.from(document.querySelectorAll('canvas'));
            out.count = canvases.length;
            for (const c of canvases) {
                const rect = c.getBoundingClientRect();
                let gl = null;
                try {
                    gl = c.getContext('webgl2') || c.getContext('webgl') ||
                         c.getContext('experimental-webgl');
                } catch (err) { gl = null; }
                const detail = {
                    width: Number(c.width) || 0,
                    height: Number(c.height) || 0,
                    css_width: Math.round(rect.width),
                    css_height: Math.round(rect.height),
                    webgl: Boolean(gl)
                };
                out.details.push(detail);
                if (detail.width >= 100 && detail.height >= 100) out.sized++;
                if (detail.webgl) out.webgl++;
                if (rect.width >= 50 && rect.height >= 50) out.visible++;
            }
            return out;
        }"""
    )


def check_viewport(browser, url, name, viewport, mobile, expect_canvas, out_dir):
    errors = []
    result = {
        "name": name,
        "viewport": viewport,
        "http_status": 0,
        "console_errors": [],
        "page_errors": [],
        "text_length": 0,
        "canvas": None,
        "screenshot": "",
        "ok": False,
        "ms": 0,
    }
    started = time.time()

    context = browser.new_context(
        viewport=viewport,
        is_mobile=mobile,
        has_touch=mobile,
        device_scale_factor=2 if mobile else 1,
        ignore_https_errors=True,
    )
    page = context.new_page()

    console_errors = []
    page_errors = []

    def on_console(msg):
        try:
            if msg.type == "error":
                console_errors.append(str(msg.text)[:400])
        except Exception:
            pass

    def on_pageerror(err):
        try:
            page_errors.append(str(err)[:400])
        except Exception:
            page_errors.append("pageerror")

    page.on("console", on_console)
    page.on("pageerror", on_pageerror)

    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
        result["http_status"] = int(response.status) if response else 0
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        page.wait_for_timeout(2500)

        try:
            text = page.evaluate(
                """() => {
                    const body = document.body;
                    if (!body) return 0;
                    return (body.innerText || '').replace(/\\s+/g, ' ').trim().length;
                }"""
            )
            result["text_length"] = int(text or 0)
        except Exception as err:
            errors.append("visible-text probe failed: %s" % err)

        shot = os.path.join(out_dir, "qa_%s.png" % name)
        try:
            page.screenshot(path=shot, full_page=False)
            result["screenshot"] = shot
        except Exception as err:
            errors.append("screenshot failed: %s" % err)

        if expect_canvas:
            try:
                canvas = _canvas_probe(page)
                result["canvas"] = canvas
                if canvas["count"] == 0:
                    errors.append("expected a <canvas>, found none")
                else:
                    if canvas["sized"] == 0:
                        errors.append(
                            "no canvas with width>=100 and height>=100 (%s)"
                            % json.dumps(canvas["details"])
                        )
                    if canvas["webgl"] == 0:
                        errors.append("no live WebGL context on any canvas")
            except Exception as err:
                errors.append("canvas probe failed: %s" % err)

        if result["http_status"] >= 400:
            errors.append("HTTP status %s" % result["http_status"])
        if console_errors:
            errors.append("%d console.error entr(ies)" % len(console_errors))
        if page_errors:
            errors.append("%d uncaught pageerror(s)" % len(page_errors))
        if result["text_length"] <= MIN_TEXT:
            errors.append(
                "visible text too short: %d <= %d" % (result["text_length"], MIN_TEXT)
            )
    except Exception as err:
        errors.append("navigation failed: %s" % err)
    finally:
        try:
            page.close()
        except Exception:
            pass
        try:
            context.close()
        except Exception:
            pass

    result["console_errors"] = console_errors[:10]
    result["page_errors"] = page_errors[:10]
    result["errors"] = errors
    result["ms"] = int((time.time() - started) * 1000)
    result["ok"] = not errors
    return result


def main():
    parser = argparse.ArgumentParser(description="Playwright QA gate")
    parser.add_argument("--url", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--expect-canvas", action="store_true")
    parser.add_argument("--timeout", type=int, default=60)
    args = parser.parse_args()

    out_dir = os.path.abspath(args.out_dir)
    os.makedirs(out_dir, exist_ok=True)

    report = {
        "ok": False,
        "url": args.url,
        "expect_canvas": bool(args.expect_canvas),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "errors": [],
        "desktop": None,
        "mobile": None,
    }

    try:
        from playwright.sync_api import sync_playwright
    except Exception as err:
        report["errors"].append("playwright import failed: %s" % err)
        _write(report, out_dir)
        print(json.dumps({"ok": False, "errors": report["errors"]}))
        return 2

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=LAUNCH_ARGS)
            try:
                report["desktop"] = check_viewport(
                    browser, args.url, "desktop", DESKTOP, False,
                    args.expect_canvas, out_dir,
                )
                report["mobile"] = check_viewport(
                    browser, args.url, "mobile", MOBILE, True,
                    args.expect_canvas, out_dir,
                )
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
    except Exception as err:
        report["errors"].append("browser launch failed: %s" % err)

    for key in ("desktop", "mobile"):
        view = report.get(key) or {}
        for err in view.get("errors") or []:
            report["errors"].append("%s: %s" % (key, err))

    report["ok"] = bool(
        report.get("desktop") and report["desktop"]["ok"]
        and report.get("mobile") and report["mobile"]["ok"]
        and not report["errors"]
    )

    _write(report, out_dir)
    print(json.dumps({
        "ok": report["ok"],
        "errors": report["errors"],
        "desktop_ms": (report.get("desktop") or {}).get("ms"),
        "mobile_ms": (report.get("mobile") or {}).get("ms"),
        "text_lengths": [
            (report.get("desktop") or {}).get("text_length"),
            (report.get("mobile") or {}).get("text_length"),
        ],
    }))
    return 0 if report["ok"] else 1


def _write(report, out_dir):
    path = os.path.join(out_dir, "qa_report.json")
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, sort_keys=True)
    except Exception as err:
        print("qa_verify: could not write report: %s" % err, file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
