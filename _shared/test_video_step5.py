#!/usr/bin/env python3
"""Deterministic mocked tests for Step 5 (video smart visual routing + cache).

No live Browser, Control-Plane, Brain, Drive, HF, Kaggle, stock API, network,
GPU or LLM call is made. Every external effect goes through ``asset_sourcing``
hooks (or a monkeypatched loopback CP transport) so all four routing proofs are
reproducible offline:

  1. cache hit valid asset -> 0 ledger / 0 GPU / 0 web-AI calls
  2. cache miss + available site -> CP/Ladder asset passes visual_check ->
     consume_credit once -> cached back -> next lookup is a cache hit
  3. corrupt web-AI asset rejected -> no credit / no cache -> clean fallback
  4. all sites EXHAUSTED or CP_PAUSED/timeout -> bounded zero-hang fallback
     HF -> Kaggle -> Stock -> Procedural with accurate gpu_route + telemetry
"""

import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import asset_sourcing  # noqa: E402
import cp_ledger  # noqa: E402

ENV_KEYS = (
    "CP_URL", "CONTROL_PLANE_URL", "CP_TOKEN_FILE", "SITE_GUIDANCE_DIR",
    "WEB_AI_SITE_TIMEOUT_SEC", "ASSET_CP_TIMEOUT_SEC", "WEB_AI_ARTIFACT_WAIT_SEC",
    "WEB_AI_PREFERRED_SITES", "ASSET_SOURCING_SITES", "CP_LEDGER_BACKEND_FILE",
    "ASSET_SOURCING_CONTEXT_FILE", "ASSET_SOURCING_PROMPT_FILE",
    "VISUAL_STYLE", "TOPIC", "FORMAT_IN", "WORKDIR", "GITHUB_WORKSPACE",
)


class EnvGuard:
    def __enter__(self):
        self.saved = {key: os.environ.get(key) for key in ENV_KEYS}
        return self

    def __exit__(self, *_exc):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _valid_kind(path, kind="image"):
    try:
        if not os.path.isfile(path) or os.path.getsize(path) < 8:
            return False, "small"
        with open(path, "rb") as fh:
            head = fh.read(8)
        if head.startswith(b"VALID"):
            return True, "ok"
        return False, "corrupt"
    except OSError:
        return False, "missing"


def _validator(kind):
    def check(path):
        return _valid_kind(path, kind)
    return check


def _write_bytes(path, prefix=b"VALID_ASSET"):
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    with open(str(path), "wb") as fh:
        fh.write(prefix + b"_" + b"x" * 64)
    return str(path)


def _storyboard(tmp):
    work = Path(tmp) / "work"
    out = work / "public"
    (out / "assets").mkdir(parents=True, exist_ok=True)
    story = {
        "title": "Test topic",
        "format": "9:16",
        "scenes": [
            {"text": "Scene one", "visual_prompt": "A cinematic orbital ring"},
            {"text": "Scene two"},
        ],
    }
    story_path = out / "storyboard.json"
    story_path.write_text(json.dumps(story, indent=2), encoding="utf-8")
    return work, out, story_path


class FakeEnv:
    """All-external-effects fake hook bundle for ``asset_sourcing``."""

    def __init__(self, ledger=None):
        self.cache = {}
        self.events = []
        self.ledger = ledger if ledger is not None else {"sites": []}
        self.consume_allowed = True
        self.validators = {"image": _validator("image"), "video": _validator("video")}
        self.handlers = {
            "generate_web_ai": self._unexpected("generate_web_ai"),
            "run_hf": self._unexpected("run_hf"),
            "run_kaggle": self._unexpected("run_kaggle"),
            "run_stock": self._unexpected("run_stock"),
            "run_procedural": self._unexpected("run_procedural"),
        }

    def _unexpected(self, name):
        def hook(*args, **kwargs):
            raise AssertionError("%s must not be called on this path" % name)
        return hook

    def set_handler(self, name, fn):
        self.handlers[name] = fn

    def count(self, name):
        return sum(1 for event in self.events if event[0] == name)

    def args_for(self, name):
        return [event[1] for event in self.events if event[0] == name]

    # --- cache hooks ---
    def list_assets(self, subfolder, prefix=""):
        self.events.append(("list_assets", (subfolder, prefix)))
        return [{"name": name} for name in sorted(self.cache.get(subfolder, {}))
                if str(name).startswith(str(prefix))]

    def download_asset(self, subfolder, remote, dest):
        self.events.append(("download_asset", (subfolder, remote)))
        data = self.cache.get(subfolder, {}).get(remote)
        if data is None:
            return False
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as fh:
            fh.write(data)
        return True

    def upload_asset(self, subfolder, path, remote):
        self.events.append(("upload_asset", (subfolder, remote, path)))
        if not os.path.isfile(path):
            return False
        with open(path, "rb") as fh:
            self.cache.setdefault(subfolder, {})[remote] = fh.read()
        return True

    # --- credit ledger hooks (real picker semantics on injected ledger) ---
    def get_ledger(self):
        self.events.append(("get_ledger", None))
        return json.loads(json.dumps(self.ledger))

    def pick_site(self, preferred, ledger):
        self.events.append(("pick_site", (preferred,)))
        return cp_ledger.pick_available_site(preferred, ledger)

    def consume_credit(self, site, amount=1):
        self.events.append(("consume_credit", (site, amount)))
        if not self.consume_allowed:
            return False, {"allowed": False, "reason": "CREDIT_EXHAUSTED"}
        return True, {"allowed": True, "site_name": site, "remaining": 1}

    # --- validators + generic dispatch hooks ---
    def validate_image(self, path):
        self.events.append(("validate_image", path))
        return self.validators["image"](path)

    def validate_video(self, path):
        self.events.append(("validate_video", path))
        return self.validators["video"](path)

    def _handler(self, name):
        def hook(*args, **kwargs):
            self.events.append((name, args))
            return self.handlers[name](*args, **kwargs)
        return hook

    def hooks(self):
        return {
            "list_assets": self.list_assets,
            "download_asset": self.download_asset,
            "upload_asset": self.upload_asset,
            "get_ledger": self.get_ledger,
            "pick_site": self.pick_site,
            "consume_credit": self.consume_credit,
            "validate_image": self.validate_image,
            "validate_video": self.validate_video,
            "generate_web_ai": self._handler("generate_web_ai"),
            "run_hf": self._handler("run_hf"),
            "run_kaggle": self._handler("run_kaggle"),
            "run_stock": self._handler("run_stock"),
            "run_procedural": self._handler("run_procedural"),
        }


def _assert_never_called(env, names):
    for name in names:
        assert env.count(name) == 0, "%s unexpectedly called: %r" % (name, env.events)


# ---------------------------------------------------------------------------
# Proof 1: cache hit = valid asset, zero ledger/GPU/web-AI calls
# ---------------------------------------------------------------------------
def test_proof1_cache_hit_zero_cost():
    with EnvGuard():
        tmp = tempfile.mkdtemp(prefix="step5_cache_")
        try:
            topic = "Orbital Rings"
            style = "3D Pixar-style cinematic"
            aspect = "9:16"
            key = asset_sourcing.make_cache_key(topic, style, aspect)
            assert re.match(r"^cache_[0-9a-f]{16}$", key), key
            assert asset_sourcing.make_cache_key("  orbital   rings ", style, "portrait") == key
            assert asset_sourcing.make_cache_key("Orbital Rings", style, "16:9") != key
            assert asset_sourcing.make_cache_key("Orbital Rings!", style, aspect) != key
            assert asset_sourcing._safe_cache_name(key + ".png", key) is True
            assert asset_sourcing._safe_cache_name(key + ".png", key) is True
            assert asset_sourcing._safe_cache_name("../" + key + ".png", key) is False
            assert asset_sourcing._safe_cache_name("cache_other.png", key) is False

            work, out, story_path = _storyboard(tmp)
            env = FakeEnv()
            # Poison the prefix with unsafe names; only the valid key may load.
            env.cache["video_assets"] = {
                key + ".png": b"VALID_CACHED_IMAGE" + b"y" * 64,
                key + "/../evil.png": b"VALID_EVIL",
                key + ".png.bak": b"VALID_OTHER",
            }
            res = asset_sourcing.run_job(
                work_dir=str(work), out_dir=str(out), storyboard_path=str(story_path),
                topic=topic, style=style, aspect=aspect, hooks=env.hooks(),
                diag_path=str(Path(tmp) / "diag.json"),
                result_json=str(Path(tmp) / "result.json"),
            )
            assert res["ok"] is True and res["route"] == "cache", res
            assert res["cached"] is True and res["cache_hits"] == 1, res
            assert res["web_ai_hits"] == 0 and res["gpu_route"] == "cache", res
            assert res["asset_sources"] == {"cache": 1}, res
            assert env.count("list_assets") == 1, env.events
            assert env.count("download_asset") == 1, env.events
            remote = env.args_for("download_asset")[0][1]
            assert remote == key + ".png", remote
            _assert_never_called(env, (
                "upload_asset", "get_ledger", "pick_site", "consume_credit",
                "generate_web_ai", "run_hf", "run_kaggle", "run_stock", "run_procedural",
            ))
            assert res["installed_rel"] == "assets/sourced_%s.png" % key, res
            installed = out / res["installed_rel"]
            assert installed.is_file() and installed.read_bytes().startswith(b"VALID"), installed
            story = json.loads(story_path.read_text(encoding="utf-8"))
            assert story["scenes"][0]["media"] == {"type": "image", "src": res["installed_rel"]}
            diag = json.loads((Path(tmp) / "diag.json").read_text(encoding="utf-8"))
            assert diag["gpu_route"] == "cache" and diag["cache_hits"] == 1, diag
            assert diag["web_ai_hits"] == 0 and diag["asset_sources"] == {"cache": 1}, diag
            result_json = json.loads((Path(tmp) / "result.json").read_text(encoding="utf-8"))
            assert result_json["route"] == "cache" and result_json["cache_hits"] == 1
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Proof 2: cache miss + available site -> CP/Ladder valid asset -> 1 credit ->
# cached back -> subsequent lookup is a cache hit
# ---------------------------------------------------------------------------
def test_proof2_cache_miss_web_ai_credit_cache():
    with EnvGuard():
        tmp = tempfile.mkdtemp(prefix="step5_webai_")
        try:
            work, out, story_path = _storyboard(tmp)
            topic, style, aspect = "Deep Sea Vents", "3D Pixar-style cinematic", "9:16"
            key = asset_sourcing.make_cache_key(topic, style, aspect)
            generated = _write_bytes(Path(tmp) / "generated.png")
            ledger = {"sites": [
                {"site_name": "site_a", "status": "AVAILABLE", "quota_limit": 5, "quota_used": 0},
                {"site_name": "site_b", "status": "EXHAUSTED", "quota_limit": 1, "quota_used": 1},
                {"site_name": "site_c", "status": "DISABLED", "quota_limit": 5, "quota_used": 0},
            ]}
            env = FakeEnv(ledger)

            def generate(site, request):
                assert site == "site_a", site
                assert request["prompt"] == "A cinematic orbital ring", request
                assert request["cache_key"] == key, request
                # Sourcing docs loaded into the driver request.
                assert "Cache first" in request["sourcing_context"], request["sourcing_context"][:80]
                assert "System Prompt" in request["sourcing_system_prompt"]
                return {"ok": True, "path": generated, "kind": "image"}

            env.set_handler("generate_web_ai", generate)
            res = asset_sourcing.run_job(
                work_dir=str(work), out_dir=str(out), storyboard_path=str(story_path),
                topic=topic, style=style, aspect=aspect,
                preferred_sites=["site_b", "site_a"], hooks=env.hooks(),
                diag_path=str(Path(tmp) / "diag.json"),
            )
            assert res["ok"] is True and res["route"] == "web_ai:site_a", res
            assert res["cached"] is False and res["cache_hits"] == 0, res
            assert res["web_ai_hits"] == 1 and res["gpu_route"] == "web_ai:site_a", res
            assert res["asset_sources"] == {"web_ai": 1}, res
            assert env.args_for("consume_credit") == [("site_a", 1)], env.events
            puts = env.args_for("upload_asset")
            assert len(puts) == 1 and puts[0][0] == "video_assets"
            assert puts[0][1] == key + ".png", puts
            assert env.cache["video_assets"][key + ".png"].startswith(b"VALID"), env.cache
            assert res["installed_rel"] == "assets/sourced_%s.png" % key, res
            assert (out / res["installed_rel"]).is_file()
            _assert_never_called(env, ("run_hf", "run_kaggle", "run_stock", "run_procedural"))
            attempts = res["attempts"]
            assert any(a.get("tier") == "web_ai" and a.get("ok") is True
                       and a.get("route") == "web_ai:site_a" for a in attempts), attempts
            # The exhausted preferred site was never attempted/charged.
            assert all(site != "site_b" for site, _amt in env.args_for("consume_credit"))

            # Second call with the same key is served from cache: 0 new credits,
            # 0 new web-AI generations, 0 GPU calls.
            ledger_before = json.loads(json.dumps(env.ledger))
            res2 = asset_sourcing.source_asset(
                topic=topic, style=style, aspect=aspect,
                work_dir=str(work), out_dir=str(out),
                storyboard_path=str(story_path), hooks=env.hooks(),
                cache_key=key,
            )
            assert res2["ok"] is True and res2["route"] == "cache" and res2["cached"] is True
            assert res2["cache_hits"] == 1 and res2["web_ai_hits"] == 0, res2
            assert env.count("generate_web_ai") == 1, env.events
            assert env.args_for("consume_credit") == [("site_a", 1)], env.events
            assert env.ledger == ledger_before
            _assert_never_called(env, ("run_hf", "run_kaggle", "run_stock", "run_procedural"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Default CP driver contract: /cp/state + navigate + ladder type/click/download
# artifact discovery; CP_PAUSED returns immediately with zero further actions.
# ---------------------------------------------------------------------------
def test_proof2b_default_cp_driver_and_paused():
    with EnvGuard():
        tmp = tempfile.mkdtemp(prefix="step5_cp_")
        orig_request = asset_sourcing._cp_request
        try:
            audit_dir = Path(tmp) / "browser_audit_step5"
            downloads = audit_dir / "downloads"
            downloads.mkdir(parents=True, exist_ok=True)
            calls = []

            def fake_cp(path, payload=None, timeout=20.0):
                calls.append((path, payload, timeout))
                if path == "/cp/state":
                    return 200, {"status": "ok", "state": "RUNNING", "paused": False,
                                 "session": {"paused": False},
                                 "audit": {"dir": str(audit_dir)}}
                if path == "/cp/action":
                    action = (payload or {}).get("action")
                    if action == "download":
                        _write_bytes(downloads / "result.png")
                    return 200, {"ok": True, "status": "ok", "decision": "ALLOW",
                                 "action": action}
                return 404, {"error": "not_found"}

            asset_sourcing._cp_request = fake_cp
            os.environ["WEB_AI_SITE_TIMEOUT_SEC"] = "5"
            os.environ["ASSET_CP_TIMEOUT_SEC"] = "2"
            guidance = {"base_url": "https://example.test/"}
            res = asset_sourcing.default_cp_generate(
                "site_a", {"prompt": "deep sea vents", "topic": "Deep Sea",
                           "timeout_sec": 5, "site_guidance": guidance})
            assert res["ok"] is True and res["path"].endswith("result.png"), res
            assert (downloads / "result.png").is_file()
            actions = [p.get("action") for path, p, _t in calls if path == "/cp/action"]
            assert actions == ["navigate", "type", "click", "download"], actions
            navig = [p for path, p, _t in calls if path == "/cp/action"][0]
            assert navig["url"].startswith("http"), navig
            typ = [p for path, p, _t in calls if path == "/cp/action"][1]
            assert typ.get("ladder") is True and typ.get("text") == "deep sea vents", typ

            # /cp/state already paused -> fail fast, no action attempted.
            calls.clear()

            def paused_state(path, payload=None, timeout=20.0):
                calls.append((path, payload, timeout))
                return 200, {"status": "ok", "state": "PAUSED_HARD", "paused": True,
                             "session": {"paused": True, "pause_reason": "human takeover"},
                             "audit": {"dir": str(audit_dir)}}

            asset_sourcing._cp_request = paused_state
            started = time.monotonic()
            res = asset_sourcing.default_cp_generate(
                "site_a", {"prompt": "x", "topic": "T", "timeout_sec": 5,
                           "site_guidance": guidance})
            elapsed = time.monotonic() - started
            assert res["ok"] is False and res["code"] == "CP_PAUSED" and res["paused"] is True, res
            assert len(calls) == 1 and calls[0][0] == "/cp/state", calls
            assert elapsed < 0.5, elapsed

            # /cp/action paused mid-flow -> 423 CP_PAUSED, no type/click.
            calls.clear()

            def paused_action(path, payload=None, timeout=20.0):
                calls.append((path, payload, timeout))
                if path == "/cp/state":
                    return 200, {"status": "ok", "state": "RUNNING", "paused": False,
                                 "session": {"paused": False},
                                 "audit": {"dir": str(audit_dir)}}
                return 423, {"status": "paused", "code": "CP_PAUSED", "paused": True,
                             "pause_reason": "human", "paused_by": "human"}

            asset_sourcing._cp_request = paused_action
            started = time.monotonic()
            res = asset_sourcing.default_cp_generate(
                "site_a", {"prompt": "x", "topic": "T", "timeout_sec": 5,
                           "site_guidance": guidance})
            elapsed = time.monotonic() - started
            assert res["ok"] is False and res["code"] == "CP_PAUSED", res
            assert len(calls) == 2 and calls[1][0] == "/cp/action", calls
            assert calls[1][1]["action"] == "navigate", calls[1]
            assert elapsed < 0.5, elapsed

            # Classification checks for CP contracts.
            cls = asset_sourcing._classify_cp_failure
            assert cls(423, {"code": "CP_PAUSED", "paused": True})["paused"] is True
            assert cls(409, {"decision": "HARD_PAUSE", "paused": True})["code"] == "CP_PAUSED"
            assert cls(0, {"detail": "refused"})["code"] == "CP_UNAVAILABLE"
            assert cls(403, {"decision": "BLOCK"})["code"] == "CP_BLOCKED"
            assert cls(401, {})["code"] == "CP_UNAUTHORIZED"
        finally:
            asset_sourcing._cp_request = orig_request
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Proof 3: corrupt web-AI result rejected before credit/cache -> clean fallback
# ---------------------------------------------------------------------------
def test_proof3_corrupt_web_ai_no_credit_no_cache():
    with EnvGuard():
        tmp = tempfile.mkdtemp(prefix="step5_corrupt_")
        try:
            work, out, story_path = _storyboard(tmp)
            topic, style, aspect = "Corrupt Test", "3D Pixar-style cinematic", "9:16"
            key = asset_sourcing.make_cache_key(topic, style, aspect)
            corrupt = _write_bytes(Path(tmp) / "bad_ai.png", prefix=b"BROKEN")
            hf_path = _write_bytes(Path(tmp) / "work" / "public" / "assets" / "hf_scene_0.png")
            ledger = {"sites": [
                {"site_name": "site_a", "status": "AVAILABLE", "quota_limit": 3, "quota_used": 0},
            ]}
            env = FakeEnv(ledger)
            env.set_handler("generate_web_ai",
                            lambda site, req: {"ok": True, "path": corrupt, "kind": "image"})
            env.set_handler("run_hf", lambda req: {"ok": True, "path": hf_path, "kind": "image"})

            res = asset_sourcing.source_asset(
                topic=topic, style=style, aspect=aspect,
                prompt="A cinematic orbital ring", work_dir=str(work), out_dir=str(out),
                storyboard_path=str(story_path), hooks=env.hooks(), cache_write=False,
            )
            assert res["ok"] is True and res["route"] == "hf_zerogpu", res
            assert res["gpu_route"] == "hf_zerogpu", res
            assert res["web_ai_hits"] == 0 and res["cache_hits"] == 0, res
            assert res["asset_sources"] == {"hf_zerogpu": 1}, res
            assert env.count("generate_web_ai") == 1, env.events
            assert env.count("consume_credit") == 0, env.events
            assert env.count("upload_asset") == 0, env.events
            assert key + ".png" not in env.cache.get("video_assets", {})
            assert env.count("run_hf") == 1, env.events
            _assert_never_called(env, ("run_kaggle", "run_stock", "run_procedural"))
            rejected = [a for a in res["attempts"]
                        if a.get("tier") == "web_ai" and a.get("code") == "VISUAL_CHECK_REJECT"]
            assert rejected and rejected[0].get("site") == "site_a", res["attempts"]
            assert any(a.get("tier") == "hf_zerogpu" and a.get("ok") is True
                       for a in res["attempts"]), res["attempts"]
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Proof 4: EXHAUSTED / CP_PAUSED / timeout -> bounded zero-hang fallback chain
# ---------------------------------------------------------------------------
def _all_exhausted_ledger():
    return {"sites": [
        {"site_name": "site_exhausted", "status": "EXHAUSTED", "quota_limit": 1, "quota_used": 1},
        {"site_name": "site_disabled", "status": "DISABLED", "quota_limit": 5, "quota_used": 0},
        {"site_name": "site_full", "status": "AVAILABLE", "quota_limit": 2, "quota_used": 2},
    ]}


def test_proof4a_exhausted_chain_to_procedural():
    with EnvGuard():
        tmp = tempfile.mkdtemp(prefix="step5_chain_")
        try:
            work, out, story_path = _storyboard(tmp)
            proc = _write_bytes(out / "assets" / "proc_fallback.mp4")
            env = FakeEnv(_all_exhausted_ledger())
            env.set_handler("run_hf", lambda req: {"ok": False, "code": "HF_FAILED"})
            env.set_handler("run_kaggle", lambda req: {"ok": False, "code": "KAGGLE_FAILED"})
            env.set_handler("run_stock", lambda req: {"ok": False, "code": "STOCK_SKIP"})
            env.set_handler("run_procedural",
                            lambda req: {"ok": True, "path": proc, "kind": "video"})
            os.environ["WEB_AI_SITE_TIMEOUT_SEC"] = "1"
            started = time.monotonic()
            res = asset_sourcing.source_asset(
                topic="Fallback Chain", style="3D Pixar-style cinematic", aspect="9:16",
                prompt="space", work_dir=str(work), out_dir=str(out),
                storyboard_path=str(story_path), hooks=env.hooks(), cache_write=False,
            )
            elapsed = time.monotonic() - started
            assert res["ok"] is True and res["route"] == "procedural", res
            assert res["gpu_route"] == "procedural", res
            assert res["cache_hits"] == 0 and res["web_ai_hits"] == 0, res
            assert res["asset_sources"] == {"procedural": 1}, res
            _assert_never_called(env, ("generate_web_ai", "consume_credit", "upload_asset"))
            assert env.count("run_hf") == 1 and env.count("run_kaggle") == 1, env.events
            assert env.count("run_stock") == 1 and env.count("run_procedural") == 1, env.events
            tiers = [a.get("tier") for a in res["attempts"]]
            idx_hf = tiers.index("hf_zerogpu")
            idx_kg = tiers.index("kaggle_t4")
            idx_st = tiers.index("stock")
            idx_pr = tiers.index("procedural")
            assert idx_hf < idx_kg < idx_st < idx_pr, tiers
            assert elapsed < 2.0, elapsed
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def test_proof4b_cp_paused_zero_hang():
    with EnvGuard():
        tmp = tempfile.mkdtemp(prefix="step5_paused_")
        try:
            work, out, story_path = _storyboard(tmp)
            hf_path = _write_bytes(out / "assets" / "hf_scene_0.png")
            ledger = {"sites": [
                {"site_name": "site_a", "status": "AVAILABLE", "quota_limit": 5, "quota_used": 0},
                {"site_name": "site_b", "status": "AVAILABLE", "quota_limit": 5, "quota_used": 0},
            ]}
            env = FakeEnv(ledger)
            env.set_handler("generate_web_ai", lambda site, req: {
                "ok": False, "code": "CP_PAUSED", "paused": True, "reason": "human takeover"})
            env.set_handler("run_hf", lambda req: {"ok": True, "path": hf_path, "kind": "image"})
            started = time.monotonic()
            res = asset_sourcing.source_asset(
                topic="Paused Test", style="3D Pixar-style cinematic", aspect="9:16",
                prompt="x", work_dir=str(work), out_dir=str(out),
                storyboard_path=str(story_path), hooks=env.hooks(), cache_write=False,
                timeout_sec=2.0,
            )
            elapsed = time.monotonic() - started
            assert res["ok"] is True and res["route"] == "hf_zerogpu", res
            assert res["gpu_route"] == "hf_zerogpu", res
            assert res["web_ai_hits"] == 0 and res["cache_hits"] == 0, res
            assert res["asset_sources"] == {"hf_zerogpu": 1}, res
            # Fail fast on paused CP: only one site attempted, zero credits used.
            assert env.count("generate_web_ai") == 1, env.events
            assert env.count("consume_credit") == 0, env.events
            assert env.count("upload_asset") == 0, env.events
            assert env.count("run_hf") == 1, env.events
            _assert_never_called(env, ("run_kaggle", "run_stock", "run_procedural"))
            paused_attempts = [a for a in res["attempts"]
                               if a.get("tier") == "web_ai" and a.get("code") == "CP_PAUSED"]
            assert paused_attempts, res["attempts"]
            assert elapsed < 1.0, elapsed

            # Kaggle route accuracy when HF fails first.
            env2 = FakeEnv(ledger)
            kg_path = _write_bytes(out / "assets" / "hf_scene_1.png")
            env2.set_handler("generate_web_ai", lambda site, req: {
                "ok": False, "code": "CP_PAUSED", "paused": True})
            env2.set_handler("run_hf", lambda req: {"ok": False, "code": "HF_FAILED"})
            env2.set_handler("run_kaggle",
                             lambda req: {"ok": True, "path": kg_path, "kind": "image"})
            res2 = asset_sourcing.source_asset(
                topic="Kaggle Route", style="3D Pixar-style cinematic", aspect="9:16",
                prompt="x", work_dir=str(work), out_dir=str(out),
                storyboard_path=str(story_path), hooks=env2.hooks(), cache_write=False,
            )
            assert res2["route"] == "kaggle_t4" and res2["gpu_route"] == "kaggle_t4", res2
            assert res2["asset_sources"] == {"kaggle_t4": 1}, res2
            assert env2.count("run_kaggle") == 1 and env2.count("run_stock") == 0, env2.events
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def test_proof4c_site_timeout_bounded_and_stock_route():
    with EnvGuard():
        tmp = tempfile.mkdtemp(prefix="step5_timeout_")
        try:
            work, out, story_path = _storyboard(tmp)
            ledger = {"sites": [
                {"site_name": "site_slow", "status": "AVAILABLE", "quota_limit": 5, "quota_used": 0},
            ]}
            env = FakeEnv(ledger)

            def slow_generate(site, req):
                time.sleep(0.5)
                return {"ok": False, "code": "LATE"}

            env.set_handler("generate_web_ai", slow_generate)
            env.set_handler("run_hf", lambda req: {"ok": False, "code": "HF_FAILED"})
            env.set_handler("run_kaggle", lambda req: {"ok": False, "code": "KAGGLE_FAILED"})
            stock_path = _write_bytes(out / "assets" / "stock_clip.mp4")
            env.set_handler("run_stock",
                            lambda req: {"ok": True, "path": stock_path, "kind": "video"})
            started = time.monotonic()
            res = asset_sourcing.source_asset(
                topic="Timeout Test", style="3D Pixar-style cinematic", aspect="9:16",
                prompt="x", work_dir=str(work), out_dir=str(out),
                storyboard_path=str(story_path), hooks=env.hooks(), cache_write=False,
                timeout_sec=0.15,
            )
            elapsed = time.monotonic() - started
            assert elapsed < 1.0, elapsed
            assert res["ok"] is True and res["route"] == "stock", res
            assert res["gpu_route"] == "stock", res
            assert res["asset_sources"] == {"stock": 1}, res
            assert env.count("consume_credit") == 0, env.events
            assert env.count("upload_asset") == 0, env.events
            assert any(a.get("tier") == "web_ai" and a.get("code") == "SITE_TIMEOUT"
                       for a in res["attempts"]), res["attempts"]
            assert env.count("run_stock") == 1, env.events
            _assert_never_called(env, ("run_procedural",))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def test_proof4e_checkpoint_reuse_skips_sourcing():
    """build_only restore with valid visuals must not re-source anything."""
    with EnvGuard():
        tmp = tempfile.mkdtemp(prefix="step5_reuse_")
        try:
            work, out, story_path = _storyboard(tmp)
            story = {
                "title": "Restored topic",
                "format": "9:16",
                "scenes": [
                    {"text": "One", "visual_prompt": "A cosmic nebula"},
                    {"text": "Two", "visual_prompt": "A glowing star"},
                    {"text": "Three", "visual_prompt": "A ringed planet"},
                ],
            }
            story_path.write_text(json.dumps(story, indent=2), encoding="utf-8")
            for index in range(3):
                path = out / "assets" / ("hf_scene_%d.png" % index)
                _write_bytes(path)
            # Mixed media.src + hf_scene_<i>.png assets must both be reused.
            (out / "assets" / "hf_scene_1.png").unlink()
            media_path = out / "assets" / "restored_scene_1.png"
            _write_bytes(media_path)
            story["scenes"][1]["media"] = {"type": "image",
                                           "src": "assets/restored_scene_1.png"}
            story_path.write_text(json.dumps(story, indent=2), encoding="utf-8")

            env = FakeEnv()
            diag = Path(tmp) / "diag.json"
            result_json = Path(tmp) / "result.json"
            res = asset_sourcing.run_job(
                work_dir=str(work), out_dir=str(out), storyboard_path=str(story_path),
                topic="Restored topic", style="3D Pixar-style cinematic", aspect="9:16",
                hooks=env.hooks(), diag_path=str(diag), result_json=str(result_json),
                reuse_existing=True,
            )
            assert res["ok"] is True, res
            assert res["route"] == "checkpoint" and res["gpu_route"] == "checkpoint", res
            assert res["asset_sources"] == {"checkpoint": 3}, res
            assert res["reused"] is True and res["reuse_count"] == 3, res
            assert res["reuse_scenes"] == [0, 1, 2], res
            assert any(a.get("tier") == "checkpoint" and a.get("ok") is True
                       for a in res["attempts"]), res["attempts"]
            assert env.count("validate_image") == 3, env.events
            _assert_never_called(env, (
                "list_assets", "download_asset", "upload_asset", "get_ledger",
                "pick_site", "consume_credit", "generate_web_ai", "run_hf",
                "run_kaggle", "run_stock", "run_procedural",
            ))
            diag_data = json.loads(diag.read_text(encoding="utf-8"))
            assert diag_data["gpu_route"] == "checkpoint", diag_data
            assert diag_data["asset_route"] == "checkpoint", diag_data
            assert diag_data["asset_sources"] == {"checkpoint": 3}, diag_data
            assert diag_data["cache_hits"] == 0 and diag_data["web_ai_hits"] == 0, diag_data
            payload = json.loads(result_json.read_text(encoding="utf-8"))
            assert payload["route"] == "checkpoint", payload

            # A missing/corrupt restored visual must fall through to sourcing.
            (out / "assets" / "restored_scene_1.png").write_bytes(b"BROKEN_" + b"x" * 64)
            env2 = FakeEnv()
            hf_path = _write_bytes(out / "assets" / "hf_new.png")
            env2.set_handler("run_hf",
                             lambda req: {"ok": True, "path": hf_path, "kind": "image"})
            res2 = asset_sourcing.source_asset(
                topic="Restored topic", style="3D Pixar-style cinematic", aspect="9:16",
                prompt="A glowing star", work_dir=str(work), out_dir=str(out),
                storyboard_path=str(story_path), hooks=env2.hooks(),
                cache_write=False, reuse_existing=True,
            )
            assert res2["route"] != "checkpoint", res2
            assert res2["route"] == "hf_zerogpu", res2
            assert env2.count("run_hf") == 1, env2.events
            assert env2.count("validate_image") >= 3, env2.events
            _assert_never_called(env2, ("generate_web_ai", "run_kaggle",
                                        "run_stock", "run_procedural"))

            # Without the reuse flag the normal routing pipeline still runs.
            env3 = FakeEnv()
            env3.set_handler("run_hf",
                             lambda req: {"ok": True, "path": hf_path, "kind": "image"})
            res3 = asset_sourcing.run_job(
                work_dir=str(work), out_dir=str(out), storyboard_path=str(story_path),
                topic="Restored topic", style="3D Pixar-style cinematic", aspect="9:16",
                hooks=env3.hooks(), reuse_existing=False,
            )
            assert res3["route"] == "hf_zerogpu", res3
            assert env3.count("run_hf") == 1 and env3.count("list_assets") == 1, env3.events
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def test_proof4d_static_contracts():
    # Never delete the upstream fallback executors.
    for name in ("hf_visuals.py", "kaggle_visuals.py", "stock_media.py",
                 "procedural_fallback.py", "visual_check.py", "callback.sh",
                 "control_plane.py", "cp_ladder.py", "cp_ledger.py"):
        assert (HERE / name).is_file(), name

    src = (HERE / "asset_sourcing.py").read_text(encoding="utf-8")
    for token in ("CACHE_SUBFOLDER = \"video_assets\"", "cache_", "make_cache_key",
                  "CP_PAUSED", "SITE_TIMEOUT", "consume_credit",
                  "gpu_route", "cache_hits", "web_ai_hits", "asset_sources",
                  "LADDER_ACTIONS", "02_VIDEO_ASSET_SOURCING_CONTEXT",
                  "hf_visuals.py", "kaggle_visuals.py", "stock_media.py",
                  "procedural_fallback.py", "video_assets",
                  "--reuse-existing", "reuse_existing", "\"route\": \"checkpoint\""):
        assert token in src, token

    hf = (HERE / "hf_visuals.py").read_text(encoding="utf-8")
    for token in ("HF_IMAGE_KEEP", "HF_SCENE_SKIP", "existing_still_ok",
                  "scene_has_valid_media"):
        assert token in hf, token

    build = (HERE / "video_build.sh").read_text(encoding="utf-8")
    for token in ("asset_sourcing.py", "ASSET_SOURCING_", "ROUTER_ROUTE",
                  "ROUTER_GPU_ROUTE", "PROCEDURAL_TIMEOUT_SEC", "GPU_ROUTE",
                  "cache_hits", "web_ai_hits", "asset_sources",
                  "--reuse-existing", "ROUTER_REUSED_CHECKPOINT",
                  "checkpoint_assets_reused", "skip reason=checkpoint_assets_reused"):
        assert token in build, token

    wf = (ROOT / ".github" / "workflows" / "video-studio.yml").read_text(encoding="utf-8")
    for token in ("actions/checkout@v7", "actions/setup-python@v7",
                  "asset_sourcing.py", "browser_boot.sh", "CP_URL",
                  "gpu_route", "cache_hits", "web_ai_hits", "asset_sources",
                  "TASK_RESULT", "callback.sh post", "GPU_ROUTE"):
        assert token in wf, token
    # Never touch the live V2 session from Video Studio's local CP.
    assert "SESSION_READY" not in wf and "V2_SESSION" not in wf
    for old in ("actions/checkout@v4", "actions/checkout@v5",
                "actions/setup-python@v4", "actions/setup-python@v5"):
        assert old not in wf, old

    # Step 6 added stage/resume_ckpt/auto_approve; nothing else may appear.
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(wf)
        on = data.get("on", data.get(True))
        inputs = on["workflow_dispatch"]["inputs"]
        assert sorted(inputs.keys()) == [
            "auto_approve", "format", "raw_folder", "resume_ckpt", "stage",
            "task_id", "topic",
        ], inputs
    except ImportError:
        pass

    docs = [
        ROOT / ".opencode" / "skills" / "video-studio" / "context" /
        "02_VIDEO_ASSET_SOURCING_CONTEXT.md",
        ROOT / ".opencode" / "skills" / "video-studio" / "system_prompts" /
        "02_VIDEO_ASSET_SOURCING_SYSTEM_PROMPT.md",
    ]
    for path in docs:
        assert path.is_file() and path.stat().st_size > 100, path


def main():
    tests = [
        ("proof1 cache hit zero ledger/gpu/web-ai", test_proof1_cache_hit_zero_cost),
        ("proof2 cache miss -> CP/Ladder valid -> 1 credit -> cached back",
         test_proof2_cache_miss_web_ai_credit_cache),
        ("proof2b default CP driver + paused fail-fast",
         test_proof2b_default_cp_driver_and_paused),
        ("proof3 corrupt web-AI rejected -> no credit/cache -> fallback",
         test_proof3_corrupt_web_ai_no_credit_no_cache),
        ("proof4a exhausted sites -> HF->Kaggle->Stock->Procedural chain",
         test_proof4a_exhausted_chain_to_procedural),
        ("proof4b CP_PAUSED zero-hang + accurate HF/Kaggle routes",
         test_proof4b_cp_paused_zero_hang),
        ("proof4c site timeout bounded + stock route",
         test_proof4c_site_timeout_bounded_and_stock_route),
        ("proof4e checkpoint reuse skips sourcing",
         test_proof4e_checkpoint_reuse_skips_sourcing),
        ("proof4d static contracts", test_proof4d_static_contracts),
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
