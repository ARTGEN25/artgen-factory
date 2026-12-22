#!/usr/bin/env python3
"""Deterministic mocked tests for Step 6 (async storyboard approval gate).

No live GPU, LLM, Drive, ffmpeg, Remotion, network or secrets call is made.
Every external effect is monkeypatched or asserted statically:

  1. preview constants + dims (9:16 / 16:9 fast low-res draft)
  2. preview CLI parsing (`--preview`, `--preview-out PATH|=PATH`)
  3. mocked assemble(): preview vs final fps/preset/crf/dims/output
  4. learn.py / learn_select.py / learn_sync.py domain=video + builder regression
  5. video_build.sh preview branch + throttled progress milestones
  6. workflow contract: 7 inputs, async edit-only exit, approval payload,
     build_only resume from checkpoint, video learnings, Node 24 actions
  7. runner.yml pin unchanged, no live V2 session touched
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PY = sys.executable
sys.path.insert(0, str(HERE))

import video_assemble  # noqa: E402
import learn_sync  # noqa: E402

RUNNER_PIN = "592791c112a7515e45c769359afc1fe429153c51"


def _run(script, *args, **kwargs):
    return subprocess.run([PY, str(HERE / script)] + list(args),
                          capture_output=True, text=True, **kwargs)


def test_preview_constants_dims():
    assert video_assemble.PREVIEW_FPS == 24
    assert video_assemble.PREVIEW_PRESET == "ultrafast"
    assert video_assemble.PREVIEW_CRF == 30
    assert video_assemble.dims("9:16") == (1080, 1920)
    assert video_assemble.dims("16:9") == (1920, 1080)
    assert video_assemble.dims("9:16", preview=True) == (480, 854)
    assert video_assemble.dims("16:9", preview=True) == (640, 360)
    assert video_assemble.preview_dims("9:16") == (480, 854)
    assert video_assemble.preview_dims("weird") == (480, 854)


def test_preview_cli_parse():
    parse = video_assemble._parse_cli
    assert parse(["assemble", "--preview"]) == ("assemble", True, None)
    assert parse(["assemble", "--preview-out", "out/x.mp4"]) == (
        "assemble", True, "out/x.mp4")
    assert parse(["assemble", "--preview-out=out/y.mp4"]) == (
        "assemble", True, "out/y.mp4")
    assert parse(["preview"]) == ("assemble", True, None)
    assert parse(["hud-specs"]) == ("hud-specs", False, None)
    for bad in (["assemble", "--preview-out"], ["assemble", "--bogus"]):
        try:
            parse(bad)
        except ValueError:
            pass
        else:
            raise AssertionError("expected ValueError for %r" % (bad,))
    assert video_assemble.main(["assemble", "--bogus"]) == 2


def test_assemble_preview_vs_final_mocked():
    tmp = tempfile.mkdtemp(prefix="video_step6_")
    old_cwd = os.getcwd()
    saved = {
        "ffprobe_duration": video_assemble.ffprobe_duration,
        "pick_sources": video_assemble.pick_sources,
        "build_segment": video_assemble.build_segment,
        "write_ass": video_assemble.write_ass,
        "subprocess_run": video_assemble.subprocess.run,
    }
    try:
        os.chdir(tmp)
        os.makedirs("public", exist_ok=True)
        os.makedirs("out", exist_ok=True)
        story = {
            "title": "T", "hook": "H", "cta": "C",
            "palette": ["#070b12", "#12203c", "#22d3ee", "#a78bfa"],
            "scenes": [
                {"kicker": "K1", "text": "one two three", "layout": "card"},
                {"kicker": "K2", "text": "four five six", "layout": "card"},
                {"kicker": "K3", "text": "seven eight nine", "layout": "card"},
            ],
        }
        Path("public/storyboard.json").write_text(json.dumps(story), encoding="utf-8")
        Path("public/voice.mp3").write_bytes(b"fake-mp3")
        Path("public/words.json").write_text("[]", encoding="utf-8")

        calls = []
        cmds = []
        video_assemble.ffprobe_duration = lambda path: 6.0
        video_assemble.pick_sources = lambda scenes: [
            ("palette", "#000000", "palette") for _ in scenes]
        video_assemble.write_ass = lambda *a, **k: 1

        def fake_build(index, kind, src, length, hud_png, w, h, c0, c1,
                       zoom_in=False, fps=30, preset="veryfast", crf=20):
            calls.append({"w": w, "h": h, "fps": fps, "preset": preset, "crf": crf})
            seg = "out/seg/seg_%02d.mp4" % index
            Path(seg).write_bytes(b"seg")

        def fake_run(cmd, *a, **k):
            cmds.append(list(cmd))
            out = cmd[-1]
            Path(out).parent.mkdir(parents=True, exist_ok=True)
            Path(out).write_bytes(b"mp4")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        video_assemble.build_segment = fake_build
        video_assemble.subprocess.run = fake_run

        os.environ["FORMAT_IN"] = "9:16"
        rc = video_assemble.assemble(preview=True)
        assert rc == 0, rc
        assert Path("out/preview.mp4").is_file()
        assert calls and all(c == {"w": 480, "h": 854, "fps": 24,
                                   "preset": "ultrafast", "crf": 30} for c in calls), calls
        assert len(calls) == 3, calls
        pcmd = cmds[-1]
        assert pcmd[-1].endswith("out/preview.mp4"), pcmd[-1]
        assert pcmd[pcmd.index("-preset") + 1] == "ultrafast"
        assert pcmd[pcmd.index("-crf") + 1] == "30"

        calls.clear()
        cmds.clear()
        os.environ["FORMAT_IN"] = "16:9"
        rc = video_assemble.assemble(preview=False)
        assert rc == 0, rc
        assert Path("out/final.mp4").is_file()
        assert calls and all(c == {"w": 1920, "h": 1080, "fps": 30,
                                   "preset": "veryfast", "crf": 20} for c in calls), calls
        fcmd = cmds[-1]
        assert fcmd[-1].endswith("out/final.mp4"), fcmd[-1]
        assert fcmd[fcmd.index("-crf") + 1] == "20"
    finally:
        os.chdir(old_cwd)
        video_assemble.ffprobe_duration = saved["ffprobe_duration"]
        video_assemble.pick_sources = saved["pick_sources"]
        video_assemble.build_segment = saved["build_segment"]
        video_assemble.write_ass = saved["write_ass"]
        video_assemble.subprocess.run = saved["subprocess_run"]
        shutil.rmtree(tmp, ignore_errors=True)


def test_learn_cli_video_and_builder():
    tmp = tempfile.mkdtemp(prefix="video_learn_")
    try:
        log = Path(tmp) / "build.log"
        log.write_text("xfade failed: ffmpeg x264 error\n", encoding="utf-8")
        vout = Path(tmp) / "video_lessons.md"
        r = _run(
            "learn.py", "--domain", "video", "--build-log", str(log),
            "--task-type", "video_studio", "--code", "OK", "--stage", "edit_only",
            "--format", "16:9", "--style", "3D Pixar-style cinematic",
            "--route", "stock", "--caption", "burned_karaoke",
            "--pacing", "hook_first", "--mistake", "edit_only", "--out", str(vout))
        assert r.returncode == 0, r.stderr
        lines = [ln for ln in vout.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert lines, "no video lessons written"
        for ln in lines:
            for token in (
                "[domain:video]", "[type:video_studio]", "[code:OK]",
                "[format:16:9]", "[style:3D_Pixar-style_cinematic]",
                "[route:stock]", "[caption:burned_karaoke]",
                "[pacing:hook_first]", "[mistake:edit_only]",
            ):
                assert token in ln, (token, ln)
        assert any("FFmpeg assembly" in ln for ln in lines), lines

        # Builder default output stays byte-compatible in shape (no domain tag).
        bout = Path(tmp) / "builder_lessons.md"
        r = _run("learn.py", "--build-log", str(log), "--task-type", "web_3d",
                 "--code", "ERR_BUILD", "--out", str(bout))
        assert r.returncode == 0, r.stderr
        blines = [ln for ln in bout.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert blines, "no builder lessons written"
        for ln in blines:
            assert ln.startswith("[type:web_3d] [code:ERR_BUILD] "), ln
            assert "[domain:video]" not in ln, ln
            for tag in ("[format:", "[route:", "[caption:", "[style:"):
                assert tag not in ln, (tag, ln)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_learn_select_domain_filters():
    tmp = tempfile.mkdtemp(prefix="video_select_")
    try:
        mixed = Path(tmp) / "mixed.md"
        v1 = ("[domain:video] [type:video_studio] [code:ERR_VIDEO] "
              "[format:9:16] video lesson ffmpeg failure")
        v2 = ("[domain:video] [type:video_studio] [code:OK] "
              "[format:16:9] video lesson recap")
        b1 = "[type:web_3d] [code:ERR_BUILD] builder lesson react build"
        mixed.write_text("\n".join([b1, v1, v2]) + "\n", encoding="utf-8")

        r = _run("learn_select.py", str(mixed), "video_studio",
                 "--domain", "video", "--max-bytes", "8000")
        assert r.returncode == 0, r.stderr
        got = [ln for ln in r.stdout.splitlines() if ln.strip()]
        assert got and all(ln.startswith("[domain:video]") for ln in got), got
        assert not any("builder lesson" in ln for ln in got), got

        r = _run("learn_select.py", str(mixed), "web_3d",
                 "--max-bytes", "8000")
        got = [ln for ln in r.stdout.splitlines() if ln.strip()]
        assert got and all("[domain:video]" not in ln for ln in got), got
        assert any("builder lesson" in ln for ln in got), got

        # Video mode falls back to all lines when no video line exists.
        only_builder = Path(tmp) / "builder.md"
        only_builder.write_text(b1 + "\n", encoding="utf-8")
        r = _run("learn_select.py", str(only_builder), "video_studio",
                 "--domain", "video")
        assert r.returncode == 0
        assert "builder lesson" in r.stdout, r.stdout

        # Byte cap still bounds output.
        r = _run("learn_select.py", str(mixed), "video_studio",
                 "--domain", "video", "--max-bytes", "80")
        assert r.returncode == 0
        assert len(r.stdout.encode("utf-8")) <= 81, len(r.stdout.encode("utf-8"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_learn_sync_domains_mocked():
    token = "ghp_FAKE_TOKEN_FOR_TESTS_ONLY"
    old_env = dict(os.environ)
    saved = {
        "LESSONS": learn_sync.LESSONS,
        "mkdtemp": learn_sync.tempfile.mkdtemp,
        "rmtree": learn_sync.shutil.rmtree,
        "run": learn_sync.subprocess.run,
    }

    def run_case(lessons_text, domain, status="VERIFIED"):
        tmp = tempfile.mkdtemp(prefix="video_sync_")
        work = os.path.join(tmp, "work")
        os.makedirs(work, exist_ok=True)
        lessons_file = os.path.join(tmp, "lessons.md")
        with open(lessons_file, "w", encoding="utf-8") as fh:
            fh.write(lessons_text)
        learn_sync.LESSONS = lessons_file
        learn_sync.tempfile.mkdtemp = lambda prefix="": work
        learn_sync.shutil.rmtree = lambda path, ignore_errors=False: None
        seen = {}
        real_run = saved["run"]

        def fake_run(cmd, *a, **k):
            if isinstance(cmd, list) and cmd[:3] == ["git", "clone", "--quiet"]:
                repo = cmd[-1]
                seen["repo"] = repo
                os.makedirs(os.path.join(repo, "learnings"), exist_ok=True)
                os.makedirs(os.path.join(repo, "sessions"), exist_ok=True)
                Path(repo, "learnings", "mistakes_fixed.md").write_text(
                    "# Mistakes fixed\n", encoding="utf-8")
                Path(repo, "sessions", "README.md").write_text(
                    "# Sessions\n\n|---|---|---|---|---|\n", encoding="utf-8")
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if isinstance(cmd, list) and "push" in cmd:
                seen["pushed"] = True
                # Simulate a token-in-stderr failure path? No: succeed.
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        os.environ["ARTGEN_PAT"] = token
        learn_sync.subprocess.run = fake_run
        try:
            rc = learn_sync.main([
                "video-studio", "video_studio", "t123", status,
                "https://github.com/ARTGEN25/artgen-factory/actions/runs/1",
                "", "", "--domain", domain])
        finally:
            if "ARTGEN_PAT" in old_env:
                os.environ["ARTGEN_PAT"] = old_env["ARTGEN_PAT"]
            else:
                os.environ.pop("ARTGEN_PAT", None)
            learn_sync.subprocess.run = saved["run"]
            learn_sync.shutil.rmtree = saved["rmtree"]
            learn_sync.tempfile.mkdtemp = saved["mkdtemp"]
        assert rc == 0, rc
        repo = seen.get("repo")
        assert repo and seen.get("pushed"), seen
        result = {
            "repo": repo,
            "pushed": seen.get("pushed"),
            "video": Path(repo, "learnings", "video.md").read_text(encoding="utf-8")
            if Path(repo, "learnings", "video.md").is_file() else "",
            "mistakes": Path(repo, "learnings", "mistakes_fixed.md").read_text(encoding="utf-8"),
            "sessions": Path(repo, "sessions", "README.md").read_text(encoding="utf-8"),
            "tmp": tmp,
        }
        saved["rmtree"](tmp, ignore_errors=True)
        return result

    try:
        lessons = (
            "[domain:video] [type:video_studio] [code:OK] video-only lesson\n"
            "[type:web_3d] [code:ERR_BUILD] builder-only lesson\n"
        )
        # Video domain: only video lines go to learnings/video.md.
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        captured = {}
        with redirect_stdout(buf):
            captured = run_case(lessons, "video")
        out = buf.getvalue()
        assert "added 1 video lessons" in out, out
        assert "video-only lesson" in captured["video"], captured["video"]
        assert "builder-only lesson" not in captured["video"], captured["video"]
        assert "builder-only lesson" not in captured["mistakes"], captured["mistakes"]
        assert "video-only lesson" not in captured["mistakes"], captured["mistakes"]
        assert "`video-studio` / `t123`" in captured["sessions"], captured["sessions"]
        assert "| VERIFIED |".replace("VERIFIED", "`VERIFIED`") in captured["sessions"]
        assert "video_studio" in captured["sessions"]
        assert token not in out, "token leaked to stdout"

        buf = io.StringIO()
        with redirect_stdout(buf):
            captured = run_case(lessons, "builder")
        out = buf.getvalue()
        assert "added 1 generic lessons" in out, out
        assert "builder-only lesson" in captured["mistakes"], captured["mistakes"]
        assert "video-only lesson" not in captured["mistakes"], captured["mistakes"]
        assert not captured["video"], "builder domain must not create video.md"

        # Invalid domain and missing PAT degrade quietly (exit 0).
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = learn_sync.main(["p", "t", "i", "OK", "u", "--domain", "bogus"])
        assert rc == 0 and "invalid --domain" in buf.getvalue()
        assert learn_sync.scrub("a TOK b", "TOK") == "a *** b"

        # Real subprocess with no ARTGEN_PAT still exits 0 and writes nothing.
        env = dict(os.environ)
        env.pop("ARTGEN_PAT", None)
        r = subprocess.run(
            [PY, str(HERE / "learn_sync.py"), "video-studio", "video_studio",
             "t1", "VERIFIED", "https://example.invalid/run", "", "",
             "--domain", "video"],
            capture_output=True, text=True, env=env)
        assert r.returncode == 0, r.stderr
        assert "ARTGEN_PAT missing" in r.stdout and "LEARN_SYNC" in r.stdout, r.stdout
    finally:
        learn_sync.LESSONS = saved["LESSONS"]
        learn_sync.tempfile.mkdtemp = saved["mkdtemp"]
        learn_sync.shutil.rmtree = saved["rmtree"]
        learn_sync.subprocess.run = saved["run"]
        os.environ = old_env


def test_video_build_preview_and_progress_static():
    src = (HERE / "video_build.sh").read_text(encoding="utf-8")
    for token in (
        'PREVIEW_ONLY="${PREVIEW_ONLY:-0}"',
        'STAGE="${STAGE:-edit_only}"',
        "progress_emit()",
        "progress_emit storyboard_preview 1 4 storyboard_preview fast",
        "progress_emit final_render 1 4 final_render fast",
        "progress_emit asset_sourcing 1 4 asset_sourcing fast",
        "progress_emit storyboard_preview 2 4 storyboard_preview fast",
        "progress_emit final_render 2 4 final_render fast",
        "progress_emit assemble_preview 3 4 assemble_preview fast",
        "progress_emit final_render 4 4 final_render fast",
        'if [ "${PREVIEW_ONLY:-0}" = "1" ]; then',
        'elif [ "${STAGE:-edit_only}" = "build_only" ]; then',
        'if [ "${STAGE:-edit_only}" = "build_only" ]; then',
        "video_assemble.py assemble --preview --preview-out out/preview.mp4",
        "VIDEO_PREVIEW_OK",
        "learn.py",
        "--domain video",
        "ARTGEN_LESSONS_OUT",
        "out/final.mp4",
        "VIDEO_BUILD_OK",
    ):
        assert token in src, token
    # build_only must never label its restore/preview run as asset_sourcing.
    first_stage = src.index("progress_emit storyboard_preview 1 4")
    build_branch = src.index('elif [ "${STAGE:-edit_only}" = "build_only" ]')
    build_label = src.index("progress_emit final_render 1 4")
    asset_label = src.index("progress_emit asset_sourcing 1 4")
    assert first_stage < build_branch < build_label < asset_label, (
        first_stage, build_branch, build_label, asset_label)
    preview_idx = src.index('if [ "${PREVIEW_ONLY:-0}" = "1" ]; then')
    preview_exit = src.index("exit 0", preview_idx)
    final_idx = src.index("progress_emit final_render 4 4")
    assert preview_idx < preview_exit < final_idx, (preview_idx, preview_exit, final_idx)

    helper = (HERE / "progress_emit.sh").read_text(encoding="utf-8")
    for token in ("TASK_PROGRESS", "artgen_progress.key", "artgen_progress.ts",
                  "artgen_progress.start", 'callback.sh" post', "exit 0",
                  "-lt 45"):
        assert token in helper, token
    env = dict(os.environ)
    env.pop("TASK_ID", None)
    env.pop("APPS_SCRIPT_URL", None)
    r = subprocess.run(["bash", str(HERE / "progress_emit.sh"),
                        "asset_sourcing", "1", "4", "asset_sourcing", "fast"],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0 and r.stdout.strip() == "", (r.returncode, r.stdout)


def test_workflow_step6_contract():
    wf_path = ROOT / ".github" / "workflows" / "video-studio.yml"
    wf = wf_path.read_text(encoding="utf-8")
    import yaml  # type: ignore

    data = yaml.safe_load(wf)
    on = data.get("on", data.get(True))
    inputs = on["workflow_dispatch"]["inputs"]
    assert sorted(inputs.keys()) == [
        "auto_approve", "format", "raw_folder", "resume_ckpt", "stage",
        "task_id", "topic",
    ], inputs
    assert inputs["stage"]["default"] == "edit_only"
    assert inputs["resume_ckpt"]["default"] == ""
    assert inputs["auto_approve"]["default"] == "false"
    assert inputs["format"]["default"] == "9:16"

    jobs = data["jobs"]
    edit = jobs["edit"]
    build = jobs["build"]
    assert "build_only" in edit["if"] and "!=" in edit["if"], edit["if"]
    b_if = build["if"]
    for needle in ("always()", "build_only", "== 'all'", "auto_approve == 'true'"):
        assert needle in b_if, (needle, b_if)

    for key in ("STAGE", "AUTO_APPROVE"):
        assert key in edit["env"], key
    for key in ("STAGE", "RESUME_CKPT", "AUTO_APPROVE", "ARTGEN_PAT", "VISUAL_STYLE"):
        assert key in build["env"], key

    edit_steps = {s.get("name"): s for s in edit["steps"] if s.get("name")}
    build_steps = {s.get("name"): s for s in build["steps"] if s.get("name")}

    mount = edit_steps["Mount video learnings (read gate)"]["run"]
    assert "learnings/video.md" in mount
    assert "learn_select.py" in mount and "--domain video" in mount
    assert "ARTGEN_PAT" in edit_steps["Mount video learnings (read gate)"]["env"]
    gv = edit_steps["Generate video"]["run"]
    assert "/tmp/video_lessons.md" in gv and "PROMPT_TEXT" in gv

    prev = edit_steps["Storyboard preview (deterministic, low-res)"]["run"]
    assert "PREVIEW_ONLY=1" in prev and "video_build.sh" in prev
    assert "/tmp/video_preview_build.log" in prev

    ckpt = edit_steps["Checkpoint"]["run"]
    for token in ("public/assets", "preview_${TASK_ID", "video_renders",
                  "storyboard_${TASK_ID", "video_assets", "out/preview.mp4",
                  "public/storyboard.json", "/tmp/preview_url.txt",
                  "/tmp/storyboard_url.txt"):
        assert token in ckpt, token

    appr = edit_steps["Report storyboard awaiting approval"]
    aif = appr["if"]
    assert "auto_approve != 'true'" in aif and "inputs.stage != 'all'" in aif, aif
    arun = appr["run"]
    for token in ("awaiting_approval", "VIDEO_STUDIO", '"approval_id"',
                  '"ckpt_name"', '"storyboard_url"', '"lowres_preview_url"',
                  '"topic"', '"format"', '"raw_folder"',
                  "callback.sh post", "STORYBOARD_AWAITING_APPROVAL"):
        assert token in arun, token
    assert "apr_" in arun and "ckpt_${TASK_ID}.tar.gz" in arun

    restore = build_steps["Restore checkpoint"]["run"]
    assert "RESUME_CKPT" in restore and "ckpt_${TASK_ID:-$RUN_ID}.tar.gz" in restore
    assert "CHECKPOINT_NONE" in restore
    assert "Reuse preview (best effort)" in build_steps
    reuse = build_steps["Reuse preview (best effort)"]["run"]
    assert "preview_${TASK_ID" in reuse and "video_renders" in reuse

    bld = build_steps["Build video (deterministic)"]["run"]
    assert 'STAGE="${STAGE:-build_only}"' in bld and "PREVIEW_ONLY=0" in bld
    assert "/tmp/video_build.log" in bld and "video_build.sh" in bld

    learn = build_steps["Video learnings (best effort)"]
    assert learn["if"] == "always()"
    lrun = learn["run"]
    for token in ("ARTGEN_PAT", "learn.py", "--domain video", "learn_select.py",
                  "learn_sync.py", "video_build.log", "VISUAL_STYLE",
                  "burned_karaoke", "hook_first", "ERR_VIDEO"):
        assert token in lrun, token

    # Node 24 action pins, no stale actions, no live V2 session from Video Studio.
    assert "actions/checkout@v7" in wf and "actions/setup-python@v7" in wf
    for old in ("actions/checkout@v4", "actions/checkout@v5",
                "actions/setup-python@v4", "actions/setup-python@v5"):
        assert old not in wf, old
    assert "SESSION_READY" not in wf and "V2_SESSION" not in wf

    # Factory runner workflow pin is untouched.
    pin = subprocess.run(["git", "hash-object", str(ROOT / ".github/workflows/runner.yml")],
                         capture_output=True, text=True, cwd=str(ROOT))
    assert pin.returncode == 0, pin.stderr
    assert pin.stdout.strip() == RUNNER_PIN, pin.stdout.strip()


def test_kaggle_bounded_queue_and_fallback():
    """QUEUED probes must be short (45s), flagless, and clean up + fail soft."""
    import kaggle_cli as kc
    import kaggle_3d as k3
    import kaggle_visuals as kv

    assert kv.GPU_MODE == "enable_gpu" and k3.GPU_MODE == "enable_gpu"
    assert kv.BATCH_PROBE_SEC == 45 and kv.QUEUE_WAIT == 45, kv.BATCH_PROBE_SEC
    assert k3.BATCH_PROBE_SEC == 45 and k3.QUEUE_WAIT == 45, k3.BATCH_PROBE_SEC
    for name in ("kaggle_visuals.py", "kaggle_3d.py"):
        source = (HERE / name).read_text(encoding="utf-8")
        assert '"machine_shape": ACCEL' not in source, name
        assert '"--accelerator", ACCEL' not in source, name
        assert "BATCH_PROBE_SEC" in source and "kaggle_session" in source, name
        assert "maximum batch" in source and "kernel push error" in source, name

    wf = (ROOT / ".github" / "workflows" / "video-studio.yml").read_text(
        encoding="utf-8")
    assert wf.count("cp _shared/kaggle_session.py /tmp/video_work/kaggle_session.py") == 2
    assert "websocket-client" in wf

    # Bounded wait: injected clock never sleeps past the 45s probe (+poll).
    now = {"t": 1000.0}

    def clock():
        return now["t"]

    def fake_sleep(sec):
        now["t"] += float(sec)

    orig_status = kc.kernel_status
    kc.kernel_status = lambda slug, timeout=45: ("QUEUED", "QUEUED")
    try:
        for mod in (kv, k3):
            now["t"] = 1000.0
            state, _last = mod.wait_for("tester/artgen-test", clock=clock,
                                        sleep=fake_sleep)
            elapsed = now["t"] - 1000.0
            assert state == "TIMEOUT_QUEUE", (mod.__name__, state)
            assert elapsed <= mod.BATCH_PROBE_SEC + mod.POLL_SECONDS, elapsed
            assert elapsed < 120, elapsed
    finally:
        kc.kernel_status = orig_status

    # Flagless push rejection (even rc=0) must be detected as a failure.
    orig_run = kc.run

    class _Proc:
        returncode = 0
        stdout = ""
        text = "Kernel push error: maximum batch GPU session count reached"

    seen = []

    def fake_run(args, timeout=30):
        seen.append(list(args))
        return _Proc()

    kc.run = fake_run
    try:
        ok, detail = kv.push("tester/artgen-vis")
        assert ok is False and "maximum batch" in detail.lower(), detail
        assert all("--accelerator" not in a for a in seen), seen
    finally:
        kc.run = orig_run

    # write_kernel metadata: enable_gpu only, never machine_shape.
    tmp = tempfile.mkdtemp(prefix="step6_kaggle_meta_")
    saved = (k3.KDIR, k3.OUTDIR, k3.KG_USER, kv.KDIR, kv.OUTDIR, kv.KG_USER)
    try:
        k3.KDIR = os.path.join(tmp, "k3d")
        k3.OUTDIR = os.path.join(tmp, "k3d_out")
        k3.KG_USER = "tester"
        k3.write_kernel("3d_orbit", 720, 1280)
        meta = json.loads(Path(k3.KDIR, "kernel-metadata.json").read_text(
            encoding="utf-8"))
        assert meta.get("enable_gpu") == "true" and "machine_shape" not in meta, meta
        src = Path(k3.KDIR, "render.py").read_text(encoding="utf-8")
        assert "WORK = " in src and "/kaggle/working/blender_3d" not in src, src[:400]
        kv.KDIR = os.path.join(tmp, "kvis")
        kv.OUTDIR = os.path.join(tmp, "kvis_out")
        kv.KG_USER = "tester"
        kv.write_kernel({"images": [{"i": 0, "prompt": "x", "w": 576, "h": 1024}],
                         "blender_b64": "", "blender_deadline": 170})
        meta = json.loads(Path(kv.KDIR, "kernel-metadata.json").read_text(
            encoding="utf-8"))
        assert meta.get("enable_gpu") == "true" and "machine_shape" not in meta, meta
        src = Path(kv.KDIR, "run.py").read_text(encoding="utf-8")
        assert "sys.exit(0)" not in src, "interactive footer must be reachable"
    finally:
        k3.KDIR, k3.OUTDIR, k3.KG_USER, kv.KDIR, kv.OUTDIR, kv.KG_USER = saved
        shutil.rmtree(tmp, ignore_errors=True)

    # QUEUED batch timeout: delete the queued kernel, then fail soft quickly.
    events = []
    saved_kv = {
        "plan": kv.plan, "write_kernel": kv.write_kernel, "push": kv.push,
        "wait_for": kv.wait_for, "record_route": kv.record_route,
        "interactive": kv._interactive_generate,
        "KG_USER": kv.KG_USER, "KG_KEY": kv.KG_KEY,
        "setup": k3.kaggle_setup, "cleanup_stale": k3.cleanup_stale,
        "delete_kernel": kc.delete_kernel,
    }
    kv.KG_USER = "tester"
    kv.KG_KEY = "test-key"
    kv.plan = lambda: ("9:16", [(0, "cosmic still")], None)
    kv.write_kernel = lambda spec: "tester/artgen-vis-test"
    kv.push = lambda slug: (True, "")
    kv.wait_for = lambda slug: ("TIMEOUT_QUEUE", "QUEUED")
    k3.kaggle_setup = lambda: None
    k3.cleanup_stale = lambda slug: 0

    def fake_delete(slug, timeout=60):
        events.append(("delete", slug))
        return True

    def fake_interactive(spec, fmt, blender, width, height):
        events.append(("interactive", len(spec["images"])))
        return 0, False

    def fake_record(route, images, blender_ok):
        events.append(("route", route, images, bool(blender_ok)))

    kc.delete_kernel = fake_delete
    kv._interactive_generate = fake_interactive
    kv.record_route = fake_record
    try:
        os.environ["KAGGLE_USERNAME"] = "tester"
        os.environ["KAGGLE_KEY"] = "test-key"
        rc = kv.main()
        assert rc == 0, rc
        assert events[0] == ("delete", "tester/artgen-vis-test"), events
        assert events[1] == ("interactive", 1), events
        assert events[2][0] == "route" and events[2][1] == "NONE", events
    finally:
        kv.plan = saved_kv["plan"]
        kv.write_kernel = saved_kv["write_kernel"]
        kv.push = saved_kv["push"]
        kv.wait_for = saved_kv["wait_for"]
        kv.record_route = saved_kv["record_route"]
        kv._interactive_generate = saved_kv["interactive"]
        kv.KG_USER = saved_kv["KG_USER"]
        kv.KG_KEY = saved_kv["KG_KEY"]
        k3.kaggle_setup = saved_kv["setup"]
        k3.cleanup_stale = saved_kv["cleanup_stale"]
        kc.delete_kernel = saved_kv["delete_kernel"]
        os.environ.pop("KAGGLE_USERNAME", None)
        os.environ.pop("KAGGLE_KEY", None)


def main():
    tests = [
        ("step6 preview constants + dims", test_preview_constants_dims),
        ("step6 preview CLI parsing", test_preview_cli_parse),
        ("step6 mocked assemble preview vs final", test_assemble_preview_vs_final_mocked),
        ("step6 learn.py --domain video + builder regression", test_learn_cli_video_and_builder),
        ("step6 learn_select.py --domain filtering", test_learn_select_domain_filters),
        ("step6 learn_sync.py --domain video mocked", test_learn_sync_domains_mocked),
        ("step6 video_build preview/progress static", test_video_build_preview_and_progress_static),
        ("step6 kaggle bounded queue + fallback", test_kaggle_bounded_queue_and_fallback),
        ("step6 workflow async approval contract", test_workflow_step6_contract),
    ]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS " + name)
        except Exception as exc:
            import traceback
            traceback.print_exc()
            failed += 1
            print("FAIL %s: %r" % (name, exc))
    print("\nRESULT pass=%d fail=%d" % (len(tests) - failed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
