"""画布执行器与画布接口（P2）离线测试：模拟 DashScope 协议 + 真实 FFmpeg，不联网、不扣费。"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from omni import auth, canvas, capabilities as C, config as cfg, graph_runner, invoke, store

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import register_media_components as R  # noqa: E402

FFMPEG = R.DEFAULT_FFMPEG if Path(R.DEFAULT_FFMPEG).is_file() else (shutil.which("ffmpeg") or R.DEFAULT_FFMPEG)
_HAS_FFMPEG = Path(FFMPEG).is_file() or bool(shutil.which(FFMPEG))


def _gen_media(tmp: Path) -> dict[str, bytes]:
    def run(args: list[str]) -> None:
        cp = subprocess.run(
            [FFMPEG, "-y", "-hide_banner", "-loglevel", "error"] + args, capture_output=True, timeout=60
        )
        if cp.returncode != 0:
            raise RuntimeError(cp.stderr.decode("utf-8", "replace"))

    img1, img2, img3 = tmp / "img1.png", tmp / "img2.png", tmp / "img3.png"
    clip1, clip2 = tmp / "clip1.mp4", tmp / "clip2.mp4"
    v1, v2 = tmp / "v1.wav", tmp / "v2.wav"
    run(["-f", "lavfi", "-i", "testsrc2=size=480x854:duration=1", "-frames:v", "1", str(img1)])
    run(["-f", "lavfi", "-i", "testsrc2=size=480x854:duration=1", "-vf", "hue=h=90", "-frames:v", "1", str(img2)])
    run(["-f", "lavfi", "-i", "testsrc2=size=480x854:duration=1", "-vf", "hue=h=180", "-frames:v", "1", str(img3)])
    run(["-f", "lavfi", "-i", "testsrc2=size=480x854:rate=24:duration=0.8", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip1)])
    run(["-f", "lavfi", "-i", "testsrc2=size=480x854:rate=24:duration=0.8", "-vf", "hue=h=120", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip2)])
    run(["-f", "lavfi", "-i", "sine=frequency=440:duration=0.5", "-c:a", "pcm_s16le", str(v1)])
    run(["-f", "lavfi", "-i", "sine=frequency=660:duration=0.6", "-c:a", "pcm_s16le", str(v2)])
    return {
        "img1": img1.read_bytes(), "img2": img2.read_bytes(), "img3": img3.read_bytes(),
        "clip1": clip1.read_bytes(), "clip2": clip2.read_bytes(),
        "v1": v1.read_bytes(), "v2": v2.read_bytes(),
    }


class _Provider:
    """模拟 DashScope 文生图 / 图生视频 / 语音合成，并统计调用次数。"""

    def __init__(self, media: dict[str, bytes]):
        self.media = media
        self.calls = {"t2i": 0, "i2v": 0, "tts": 0}
        self.i2v_bodies: list[dict] = []
        self.task_prompt: dict[str, str] = {}
        self.base = ""
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _json(self, obj, code=200):
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                except ValueError:
                    return self._json({"error": "bad json"}, 400)
                p = urlsplit(self.path).path
                if p.endswith("/multimodal-generation/generation"):
                    if body.get("model") == "qwen3-tts-flash":
                        text = str((body.get("input") or {}).get("text") or "")
                        outer.calls["tts"] += 1
                        if "FAIL" in text:
                            return self._json({"error": "mock tts fail"}, 500)
                        key = "v1" if "第一句" in text else "v2"
                        return self._json({"output": {"audio": {"url": f"{outer.base}/media/{key}.wav"}}})
                    prompt = str(body["input"]["messages"][0]["content"][0]["text"])
                    outer.calls["t2i"] += 1
                    if "FAIL" in prompt:
                        return self._json({"error": "mock t2i fail"}, 500)
                    key = "img3" if "改成" in prompt else ("img2" if "镜头二" in prompt else "img1")
                    return self._json(
                        {
                            "output": {
                                "choices": [
                                    {
                                        "finish_reason": "stop",
                                        "message": {
                                            "role": "assistant",
                                            "content": [{"image": f"{outer.base}/media/{key}.png"}],
                                        },
                                    }
                                ]
                            }
                        }
                    )
                if p.endswith("/video-generation/video-synthesis"):
                    outer.calls["i2v"] += 1
                    outer.i2v_bodies.append(body)
                    prompt = str((body.get("input") or {}).get("prompt") or "")
                    if "FAIL" in prompt:
                        return self._json({"error": "mock i2v fail"}, 500)
                    tid = f"task-{outer.calls['i2v']}"
                    outer.task_prompt[tid] = prompt
                    return self._json({"output": {"task_id": tid, "task_status": "PENDING"}})
                return self._json({"error": "not found"}, 404)

            def do_GET(self):  # noqa: N802
                p = urlsplit(self.path).path
                if p.startswith("/api/v1/tasks/"):
                    tid = p.rsplit("/", 1)[1]
                    prompt = outer.task_prompt.get(tid, "")
                    key = "clip2" if ("横移" in prompt or "改" in prompt) else "clip1"
                    return self._json(
                        {
                            "output": {
                                "task_id": tid,
                                "task_status": "SUCCEEDED",
                                "video_url": f"{outer.base}/media/{key}.mp4",
                            }
                        }
                    )
                if p.startswith("/media/"):
                    key = p[len("/media/"):].rsplit(".", 1)[0]
                    raw = outer.media.get(key, b"")
                    if not raw:
                        return self._json({"error": "missing"}, 404)
                    ctype = (
                        "video/mp4" if key.startswith("clip")
                        else ("image/png" if key.startswith("img") else "audio/wav")
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                return self._json({"error": "not found"}, 404)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


class RunnerBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omni_runner_"))
        self._old = (cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR, cfg.CONFIG_DIR, cfg.WORKSPACE_DIR)
        self._old_env = {k: os.environ.get(k) for k in ("DASHSCOPE_API_KEY", "PATH")}
        cfg.DATA_DIR = self.tmp / "data"
        cfg.DB_PATH = cfg.DATA_DIR / "omni.db"
        cfg.BLOB_DIR = cfg.DATA_DIR / "blobs"
        cfg.WORKSPACE_DIR = cfg.DATA_DIR / "workspace"
        cfg.CONFIG_DIR = self.tmp / "config"
        cfg.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        for name in ("policy.json", "models.json", "roles.json"):
            src = ROOT / "config" / name
            if src.exists():
                shutil.copy(src, cfg.CONFIG_DIR / name)
        for sub in ("contracts", "templates"):
            (cfg.CONFIG_DIR / sub).mkdir(exist_ok=True)
            for p in sorted((ROOT / "config" / sub).glob("*.json")):
                shutil.copy(p, cfg.CONFIG_DIR / sub / p.name)
        os.environ.pop("DASHSCOPE_API_KEY", None)
        if not _HAS_FFMPEG:
            self.skipTest(f"ffmpeg not found at {FFMPEG}")
        os.environ["PATH"] = str(Path(FFMPEG).parent) + os.pathsep + (self._old_env["PATH"] or "")
        self.media = _gen_media(self.tmp)
        self.provider = _Provider(self.media)
        store.init_db()
        self.uid = auth.create_user("alice", "password12")["id"]
        self.uid2 = auth.create_user("bob", "password12")["id"]
        auth.add_api_key(self.uid, "dashscope", "sk-alice-test-key")
        specs = R.build_specs(base_url=self.provider.base, ffmpeg=FFMPEG)
        for name, (summary, spec) in specs.items():
            C.save_capability("component", name, spec=spec, summary=summary, status="active")
        C.save_capability(
            "component",
            "text_prompt",
            spec={"type": "prompt", "template": "标题：{{topic}}", "inputs": {"topic": {"required": True}}},
            summary="简单提示词组件",
        )

    def tearDown(self):
        self.provider.close()
        cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR, cfg.CONFIG_DIR, cfg.WORKSPACE_DIR = self._old
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_canvas(self, title: str = "两镜短片") -> str:
        values = {
            "shot1_prompt": "镜头一：雨夜街头",
            "shot2_prompt": "镜头二：霓虹灯下",
            "narration": "第一句旁白",
            "filename": "short_test.mp4",
        }
        cv = canvas.create_from_template("short_drama_two_shots", values, owner_id=self.uid, title=title)
        res = canvas.apply_ops(
            cv["id"],
            self.uid,
            cv["version"],
            [{"op": "update_node", "id": "final", "set_params": {"out": str(self.tmp / "out_final.mp4")}}],
            note="测试输出到临时目录",
        )
        self.assertTrue(res["validation"]["ok"], res["validation"])
        return cv["id"]

    def do_run(self, cid: str, **kw):
        res = graph_runner.run_canvas(cid, self.uid, **kw)
        run_id = res["run"]["run_id"]
        nodes = graph_runner.get_run(cid, run_id, self.uid)["nodes"]
        return res, {n["node_id"]: n for n in nodes}


class TestGraphRunner(RunnerBase):
    def test_two_shot_run_then_cache_and_force(self):
        cid = self.make_canvas()
        res, nodes = self.do_run(cid)
        run = res["run"]
        self.assertEqual(run["status"], "done", nodes)
        self.assertEqual(run["done"], 6)
        self.assertEqual(run["cached"], 0)
        self.assertEqual(run["calls"], 6)
        self.assertEqual(self.provider.calls, {"t2i": 2, "i2v": 2, "tts": 1})

        final_aid = nodes["final"]["asset_ids"][0]
        asset = store.get_asset(final_aid)
        self.assertEqual(asset["type"], "video")
        self.assertTrue(asset["meta"]["mime"].startswith("video/mp4"))
        self.assertEqual(int(asset["user_id"]), self.uid)
        path = Path(invoke.materialize_asset(final_aid))
        self.assertGreater(path.stat().st_size, 5000)
        cp = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path)], capture_output=True, text=True)
        m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", cp.stderr)
        self.assertIsNotNone(m, cp.stderr[-400:])
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        self.assertAlmostEqual(dur, 1.6, delta=0.45, msg=f"unexpected composed duration: {dur}")

        # 图生视频收到的是真实 PNG 的 data URI；运镜提示词来自各自组参数
        self.assertEqual(len(self.provider.i2v_bodies), 2)
        for body in self.provider.i2v_bodies:
            self.assertTrue(body["input"]["img_url"].startswith("data:image/png;base64,"))
        prompts = sorted(b["input"]["prompt"] for b in self.provider.i2v_bodies)
        self.assertEqual(prompts, ["镜头缓慢推近", "镜头缓慢横移"])
        # tts 与 compose 产物都归属所有者
        self.assertEqual(int(store.get_asset(nodes["voice"]["asset_ids"][0])["user_id"]), self.uid)

        # 无改动再跑：没有脏节点，不调用任何组件
        plan = graph_runner.plan_run(cid, self.uid)
        self.assertEqual(plan["dirty"], [])
        res2, _ = self.do_run(cid)
        self.assertEqual(res2["run"]["targets"], [])
        self.assertEqual(res2["run"]["done"], 0)
        self.assertEqual(res2["run"]["status"], "done")
        self.assertEqual(self.provider.calls, {"t2i": 2, "i2v": 2, "tts": 1})

        # 全量运行但内容未变：全部命中缓存
        res3, n3 = self.do_run(cid, scope="all")
        self.assertEqual(res3["run"]["status"], "done")
        self.assertEqual(res3["run"]["cached"], 6)
        self.assertEqual(res3["run"]["calls"], 0)
        self.assertEqual(self.provider.calls, {"t2i": 2, "i2v": 2, "tts": 1})
        self.assertEqual(n3["final"]["asset_ids"], [final_aid])
        self.assertTrue(all(n["cache_hit"] == 1 for n in n3.values()))

        # 强制重跑：绕过缓存，全部重新调用
        res4, n4 = self.do_run(cid, scope="all", force=True)
        self.assertEqual(res4["run"]["status"], "done")
        self.assertEqual(res4["run"]["calls"], 6)
        self.assertEqual(res4["run"]["cached"], 0)
        self.assertEqual(self.provider.calls, {"t2i": 4, "i2v": 4, "tts": 2})
        self.assertTrue(all(n["cache_hit"] == 0 for n in n4.values()))

    def test_reorder_slots_only_recompose(self):
        cid = self.make_canvas()
        res, nodes = self.do_run(cid)
        aid0 = nodes["final"]["asset_ids"][0]
        base = canvas.get_canvas(cid, self.uid)["version"]
        out = canvas.apply_ops(
            cid,
            self.uid,
            base,
            [{"op": "reorder_port", "node": "final", "port": "videos", "edge_ids": ["e4", "e3"]}],
            note="交换镜头顺序",
        )
        self.assertTrue(out["changed"])
        self.assertEqual(out["version"], base + 1)
        self.assertTrue(out["validation"]["ok"], out["validation"])
        state = graph_runner.canvas_state(cid, self.uid)
        self.assertEqual(state["dirty"], ["final"])
        self.assertEqual(state["nodes"]["shot1_t2i"]["state"], "done")
        self.assertEqual(state["nodes"]["final"]["state"], "dirty")

        calls_before = dict(self.provider.calls)
        res2, nodes2 = self.do_run(cid)
        self.assertEqual(res2["run"]["targets"], ["final"])
        self.assertEqual(res2["run"]["calls"], 1)
        self.assertEqual(res2["run"]["cached"], 0)
        self.assertEqual(self.provider.calls, calls_before, "调整槽位不应新增生成类调用")
        aid1 = nodes2["final"]["asset_ids"][0]
        self.assertNotEqual(aid1, aid0)
        self.assertEqual(store.get_asset(aid1)["type"], "video")

        # 再换回原顺序：输入内容与最初一致 → 直接复用最初的成片
        base2 = canvas.get_canvas(cid, self.uid)["version"]
        canvas.apply_ops(
            cid, self.uid, base2,
            [{"op": "reorder_port", "node": "final", "port": "videos", "edge_ids": ["e3", "e4"]}],
        )
        res3, nodes3 = self.do_run(cid)
        self.assertEqual(res3["run"]["targets"], ["final"])
        self.assertEqual(res3["run"]["calls"], 0)
        self.assertEqual(res3["run"]["cached"], 1)
        self.assertEqual(nodes3["final"]["asset_ids"], [aid0])

    def test_change_one_shot_param_reruns_branch_with_cache(self):
        cid = self.make_canvas()
        self.do_run(cid)
        before = dict(self.provider.calls)
        base = canvas.get_canvas(cid, self.uid)["version"]
        out = canvas.apply_ops(
            cid, self.uid, base,
            [{"op": "update_node", "id": "shot1_t2i", "set_params": {"prompt": "镜头一：改成白天"}}],
        )
        self.assertTrue(out["validation"]["ok"], out["validation"])
        plan = graph_runner.plan_run(cid, self.uid)
        self.assertEqual(plan["dirty"], ["shot1_t2i", "shot1_i2v", "final"])
        self.assertEqual(plan["dirty_reasons"]["shot1_t2i"], "节点参数、连线、组参数或能力版本有变化")
        self.assertIn("上游节点 shot1_i2v 待重跑", plan["dirty_reasons"]["final"])

        res, nodes = self.do_run(cid)
        self.assertEqual(res["run"]["targets"], ["shot1_t2i", "shot1_i2v", "final"])
        self.assertEqual(res["run"]["status"], "done")
        # 只重调 shot1 的文生图与图生视频；shot2 与配音不在范围内；成片因输入内容未变命中缓存
        self.assertEqual(self.provider.calls["t2i"], before["t2i"] + 1)
        self.assertEqual(self.provider.calls["i2v"], before["i2v"] + 1)
        self.assertEqual(self.provider.calls["tts"], before["tts"])
        self.assertEqual(nodes["shot1_t2i"]["cache_hit"], 0)
        self.assertEqual(nodes["shot1_i2v"]["cache_hit"], 0)
        self.assertEqual(nodes["final"]["cache_hit"], 1)
        self.assertEqual(res["run"]["calls"], 2)
        self.assertEqual(res["run"]["cached"], 1)
        self.assertNotIn("shot2_t2i", nodes)
        self.assertNotIn("voice", nodes)

    def test_node_scope_force_and_cache_reuse(self):
        cid = self.make_canvas()
        self.do_run(cid)
        before = dict(self.provider.calls)
        res, _ = self.do_run(cid, scope="nodes", node_ids=["voice"])
        self.assertEqual(res["run"]["targets"], ["voice"])
        self.assertEqual(res["run"]["cached"], 1)
        self.assertEqual(res["run"]["calls"], 0)

        res, nodes = self.do_run(cid, scope="nodes", node_ids=["voice"], force=True)
        self.assertEqual(res["run"]["calls"], 1)
        self.assertEqual(res["run"]["cached"], 0)
        self.assertEqual(nodes["voice"]["cache_hit"], 0)
        self.assertEqual(self.provider.calls["tts"], before["tts"] + 1)

        # 配音强制重跑后产物内容相同 → 下游成片仍可复用缓存
        res, _ = self.do_run(cid, scope="nodes", node_ids=["final"])
        self.assertEqual(res["run"]["cached"], 1)
        self.assertEqual(res["run"]["calls"], 0)

        # force 列表只绕过指定节点的缓存
        res, nodes = self.do_run(cid, scope="nodes", node_ids=["voice", "final"], force=["voice"])
        self.assertEqual(res["run"]["calls"], 1)
        self.assertEqual(nodes["voice"]["cache_hit"], 0)
        self.assertEqual(nodes["final"]["cache_hit"], 1)

        with self.assertRaises(canvas.CanvasError):
            graph_runner.plan_run(cid, self.uid, scope="nodes", node_ids=["nope"])
        with self.assertRaises(canvas.CanvasError):
            graph_runner.plan_run(cid, self.uid, scope="bogus")

    def test_group_param_change_only_reruns_referencing_nodes(self):
        cid = self.make_canvas()
        self.do_run(cid)
        before = dict(self.provider.calls)
        base = canvas.get_canvas(cid, self.uid)["version"]
        out = canvas.apply_ops(
            cid, self.uid, base,
            [{"op": "set_group", "id": "g_shot1", "set_params": {"motion": "镜头缓慢推近（改）"}}],
            note="改镜头 1 运镜",
        )
        self.assertTrue(out["validation"]["ok"], out["validation"])
        plan = graph_runner.plan_run(cid, self.uid)
        self.assertEqual(plan["dirty"], ["shot1_i2v", "final"])

        res, nodes = self.do_run(cid)
        self.assertEqual(res["run"]["targets"], ["shot1_i2v", "final"])
        self.assertEqual(self.provider.calls["t2i"], before["t2i"], "未引用该组参数的文生图不应重跑")
        self.assertEqual(self.provider.calls["i2v"], before["i2v"] + 1)
        self.assertEqual(self.provider.i2v_bodies[-1]["input"]["prompt"], "镜头缓慢推近（改）")
        # 运镜变化 → 图生视频产物不同 → 成片输入变化 → 重新合成
        self.assertEqual(res["run"]["calls"], 2)
        self.assertEqual(res["run"]["cached"], 0)
        self.assertEqual(nodes["final"]["status"], "done")

    def test_failure_isolation_and_retry(self):
        cid = self.make_canvas()
        self.do_run(cid)
        before = dict(self.provider.calls)
        base = canvas.get_canvas(cid, self.uid)["version"]
        canvas.apply_ops(
            cid, self.uid, base,
            [
                {"op": "update_node", "id": "shot1_t2i", "set_params": {"prompt": "镜头一：改成白天"}},
                {"op": "update_node", "id": "shot2_t2i", "set_params": {"prompt": "FAIL 镜头二"}},
            ],
        )
        res, nodes = self.do_run(cid)
        run = res["run"]
        self.assertEqual(run["status"], "partial")
        self.assertEqual(run["errors"], 1)
        self.assertEqual(run["blocked"], 2)
        self.assertEqual(nodes["shot2_t2i"]["status"], "error")
        self.assertIn("mock t2i fail", nodes["shot2_t2i"]["error"])
        self.assertEqual(nodes["shot2_i2v"]["status"], "blocked")
        self.assertIn("shot2_t2i", nodes["shot2_i2v"]["error"])
        self.assertEqual(nodes["final"]["status"], "blocked")
        # 另一分支照常完成
        self.assertEqual(nodes["shot1_t2i"]["status"], "done")
        self.assertEqual(nodes["shot1_i2v"]["status"], "done")
        self.assertEqual(self.provider.calls["t2i"], before["t2i"] + 2)
        self.assertEqual(self.provider.calls["i2v"], before["i2v"] + 1)
        self.assertEqual(self.provider.calls["tts"], before["tts"])
        state = graph_runner.canvas_state(cid, self.uid)
        self.assertEqual(state["nodes"]["shot2_t2i"]["state"], "error")
        self.assertEqual(state["nodes"]["shot2_i2v"]["state"], "blocked")
        self.assertEqual(state["nodes"]["shot1_i2v"]["state"], "done")

        # 修好 shot2 后重试：只跑失败 / 受阻分支；内容与历史一致的下游直接命中缓存
        base = canvas.get_canvas(cid, self.uid)["version"]
        canvas.apply_ops(
            cid, self.uid, base,
            [{"op": "update_node", "id": "shot2_t2i", "set_params": {"prompt": "镜头二：修复后"}}],
        )
        plan = graph_runner.plan_run(cid, self.uid)
        self.assertEqual(plan["dirty"], ["shot2_t2i", "shot2_i2v", "final"])
        before2 = dict(self.provider.calls)
        res2, nodes2 = self.do_run(cid)
        self.assertEqual(res2["run"]["status"], "done")
        self.assertEqual(res2["run"]["targets"], ["shot2_t2i", "shot2_i2v", "final"])
        self.assertEqual(self.provider.calls["t2i"], before2["t2i"] + 1)
        self.assertEqual(self.provider.calls["i2v"], before2["i2v"])
        self.assertEqual(nodes2["shot2_i2v"]["cache_hit"], 1)
        self.assertEqual(nodes2["final"]["cache_hit"], 1)
        self.assertEqual(res2["run"]["calls"], 1)
        self.assertEqual(res2["run"]["cached"], 2)

    def test_budget_blocks_calls_beyond_limit(self):
        cid = self.make_canvas()
        res, nodes = self.do_run(cid, scope="all", force=True, max_calls=2, workers=1)
        run = res["run"]
        self.assertEqual(run["status"], "partial")
        self.assertEqual(run["calls"], 2)
        self.assertEqual(run["done"], 2)
        self.assertEqual(run["errors"], 0)
        self.assertEqual(run["blocked"], 4)
        self.assertEqual(run["max_calls"], 2)
        self.assertEqual(self.provider.calls, {"t2i": 2, "i2v": 0, "tts": 0})
        blocked = [n for n in nodes.values() if n["status"] == "blocked"]
        self.assertEqual(len(blocked), 4)
        self.assertTrue(any("上限 2" in n["error"] for n in blocked), blocked)

    def test_missing_key_precheck_does_not_call_provider(self):
        cv = canvas.create_from_template(
            "short_drama_two_shots",
            {
                "shot1_prompt": "镜头一：雨夜街头",
                "shot2_prompt": "镜头二：霓虹灯下",
                "narration": "第一句旁白",
            },
            owner_id=self.uid2,
            title="bob 的短片",
        )
        with self.assertRaises(graph_runner.MissingKeyError) as cm:
            graph_runner.run_canvas(cv["id"], self.uid2)
        self.assertEqual(cm.exception.missing, ["DASHSCOPE_API_KEY"])
        self.assertEqual(self.provider.calls, {"t2i": 0, "i2v": 0, "tts": 0})
        self.assertEqual(graph_runner.list_runs(cv["id"], self.uid2), [])

    def test_apply_ops_versioning_conflict_and_rollback(self):
        cid = self.make_canvas()
        self.assertEqual(canvas.get_canvas(cid, self.uid)["version"], 2)
        ops = [
            {"op": "add_node", "id": "topic", "capability": "text_prompt", "title": "写分镜", "params": {"topic": "两镜短片"}},
            {"op": "update_node", "id": "shot1_t2i", "title": "镜头1 出图", "set_params": {"size": "1024*1024"}},
            {"op": "update_node", "id": "shot1_t2i", "unset_params": ["size"]},
            {"op": "set_group", "id": "g_style", "title": "风格", "params": {"mood": "冷色"}},
            {"op": "set_node_group", "id": "voice", "group": "g_style"},
            {"op": "add_edge", "from": ["shot1_t2i", "image"], "to": ["voice", "text"], "id": "e_x"},
            {"op": "remove_edge", "id": "e_x"},
            {"op": "remove_node", "id": "topic"},
            {"op": "set_title", "title": "两镜短片 v2"},
        ]
        out = canvas.apply_ops(cid, self.uid, 2, ops, note="批量修改")
        self.assertTrue(out["changed"])
        self.assertEqual(out["version"], 3)
        self.assertEqual(out["title"], "两镜短片 v2")
        self.assertEqual(out["applied"], len(ops))
        self.assertTrue(out["validation"]["ok"], out["validation"])
        g = out["graph"]
        n_by_id = {n["id"]: n for n in g["nodes"]}
        self.assertEqual(n_by_id["shot1_t2i"]["title"], "镜头1 出图")
        self.assertNotIn("size", n_by_id["shot1_t2i"]["params"])
        self.assertEqual(n_by_id["voice"]["group"], "g_style")
        self.assertIn("g_style", [x["id"] for x in g["groups"]])
        self.assertNotIn("topic", n_by_id)

        events = canvas.list_events(cid, self.uid)
        op_ev = [e for e in events if e["kind"] == "ops" and e["version"] == 3]
        self.assertEqual(len(op_ev), 1)
        self.assertEqual(len(op_ev[0]["payload"]["ops"]), len(ops))
        self.assertIn(2, [e["version"] for e in events if e["kind"] == "ops"])

        # 乐观并发：旧 base_version 冲突
        with self.assertRaises(canvas.VersionConflict):
            canvas.apply_ops(cid, self.uid, 2, [{"op": "set_title", "title": "x"}])
        # 空操作不产生新版本
        out2 = canvas.apply_ops(cid, self.uid, 3, [])
        self.assertFalse(out2["changed"])
        self.assertEqual(out2["version"], 3)
        # 非法操作整批失败（不产生版本、不留下半截修改）
        with self.assertRaises(canvas.CanvasError) as cm:
            canvas.apply_ops(
                cid, self.uid, 3,
                [
                    {"op": "update_node", "id": "voice", "title": "临时"},
                    {"op": "remove_node", "id": "ghost"},
                ],
            )
        self.assertIn("第 2 个操作", str(cm.exception))
        self.assertEqual(canvas.get_canvas(cid, self.uid)["version"], 3)
        self.assertEqual(next(n for n in canvas.get_canvas(cid, self.uid)["graph"]["nodes"] if n["id"] == "voice")["title"], "旁白配音")
        # reorder_port 要求完整排列
        with self.assertRaises(canvas.CanvasError):
            canvas.apply_ops(cid, self.uid, 3, [
                {"op": "reorder_port", "node": "final", "port": "videos", "edge_ids": ["e3"]}
            ])

        # 回滚到 v1：生成新版本 v4，历史保留
        rb = canvas.rollback(cid, self.uid, 1)
        self.assertEqual(rb["version"], 4)
        vers = canvas.versions(cid, self.uid)
        self.assertEqual(len(vers), 4)
        self.assertEqual(vers[0]["version"], 4)
        self.assertEqual(vers[0]["source"], "rollback")
        # 跨用户访问一律 404
        with self.assertRaises(canvas.CanvasNotFound):
            canvas.apply_ops(cid, self.uid2, None, [{"op": "set_title", "title": "hack"}])

    def test_save_as_template_promote_and_publish_guard(self):
        img_aid = store.put_asset(
            self.media["img1"], type="image", source="user", state="原始",
            meta={"filename": "ref.png"}, user_id=self.uid,
        )
        graph = {
            "schema": 1,
            "nodes": [
                {"id": "vid", "title": "图生视频", "capability": "dashscope_i2v",
                 "params": {"img": img_aid, "prompt": "镜头缓慢推近"}}
            ],
            "edges": [],
            "groups": [],
        }
        cv = canvas.new_canvas(self.uid, "参考图生视频", graph)
        self.assertTrue(cv["validation"]["ok"], cv["validation"])
        tpl = canvas.save_canvas_as_template(
            cv["id"], self.uid, "参考图生视频模板",
            description="用参考图生成镜头",
            promote=[{"name": "motion", "node": "vid", "param": "prompt", "description": "运动与运镜"}],
        )
        self.assertEqual(tpl["scope"], "personal")
        self.assertEqual(tpl["owner_id"], self.uid)
        by_name = {p["name"]: p for p in tpl["params_schema"]}
        self.assertIn("vid_img", by_name)
        self.assertEqual(by_name["vid_img"]["type"], "asset")
        self.assertNotIn("default", by_name["vid_img"])
        self.assertEqual(by_name["motion"]["default"], "镜头缓慢推近")
        vid = tpl["graph"]["nodes"][0]
        self.assertEqual(vid["params"]["img"], "$param.vid_img")
        self.assertEqual(vid["params"]["prompt"], "$param.motion")

        # 未绑定素材 → 缺必填参数错误
        inst = canvas.instantiate_template(tpl["id"], {}, owner_id=self.uid)
        self.assertFalse(inst["validation"]["ok"])
        codes = [f["code"] for f in inst["validation"]["findings"] if f["level"] == "error"]
        self.assertIn("structure.missing_param", codes)
        # 绑定自己的素材 → 通过，且默认值自动生效
        inst2 = canvas.instantiate_template(tpl["id"], {"vid_img": img_aid}, owner_id=self.uid)
        self.assertTrue(inst2["validation"]["ok"], inst2["validation"])
        self.assertEqual(inst2["graph"]["nodes"][0]["params"]["prompt"], "镜头缓慢推近")
        # 绑定别人的素材 → 资产归属报错
        bob_aid = store.put_asset(
            self.media["img2"], type="image", source="user", state="原始",
            meta={"filename": "bob.png"}, user_id=self.uid2,
        )
        inst3 = canvas.instantiate_template(tpl["id"], {"vid_img": bob_aid}, owner_id=self.uid)
        self.assertFalse(inst3["validation"]["ok"])
        self.assertIn("structure.asset_forbidden", [f["code"] for f in inst3["validation"]["findings"]])
        # 个人模板对其他用户不可见
        self.assertIsNone(canvas.get_template(tpl["id"], owner_id=self.uid2))
        self.assertNotIn(tpl["id"], [t["id"] for t in canvas.list_templates(owner_id=self.uid2)])

        # 发布到团队库：只含 HTTP 组件的模板允许
        team = canvas.publish_template(tpl["id"], actor_id=self.uid)
        self.assertEqual(team["scope"], "team")
        self.assertEqual(team["owner_id"], 0)
        self.assertEqual(team["name"], "参考图生视频模板")
        listed = canvas.list_templates(owner_id=self.uid, scope="team")
        self.assertIn(team["id"], [t["id"] for t in listed])

        # 含命令类能力的模板（成片合成）不能发布到团队库
        cid = self.make_canvas()
        tpl2 = canvas.save_canvas_as_template(cid, self.uid, "两镜短片模板", description="两镜")
        self.assertEqual(tpl2["params_schema"], [])
        with self.assertRaises(canvas.CanvasError) as cm:
            canvas.publish_template(tpl2["id"], actor_id=self.uid)
        self.assertIn("命令类能力", str(cm.exception))

    def test_node_model_param_forwarded_and_recorded_in_usage(self):
        """P5：媒体模型通过节点 params.model 选择（不限制取值），调用实际使用并记入 usage。"""
        cid = self.make_canvas()
        cv = canvas.get_canvas(cid, self.uid)
        base_ver = cv["version"]
        res = canvas.apply_ops(
            cid,
            self.uid,
            cv["version"],
            [
                {"op": "update_node", "id": "shot1_t2i", "set_params": {"model": "happy-image-1"}},
                {"op": "update_node", "id": "shot1_i2v", "set_params": {"model": "happywan-1.0"}},
            ],
            note="选择媒体模型",
        )
        self.assertTrue(res["validation"]["ok"], res["validation"])
        run, nodes = self.do_run(cid)
        self.assertEqual(run["run"]["status"], "done", nodes)
        self.assertEqual(nodes["shot1_i2v"]["usage"].get("model"), "happywan-1.0")
        self.assertEqual(nodes["shot1_t2i"]["usage"].get("model"), "happy-image-1")
        self.assertTrue(
            any(b.get("model") == "happywan-1.0" for b in self.provider.i2v_bodies),
            self.provider.i2v_bodies,
        )
        self.assertNotIn("model", nodes["voice"]["usage"])
        diff = canvas.diff_versions(cid, self.uid, base_ver, res["version"])
        fields = {(n["id"], c["field"]) for n in diff["nodes"]["changed"] for c in n["changes"]}
        self.assertIn(("shot1_i2v", "params.model"), fields)


class TestCanvasWeb(RunnerBase):
    def setUp(self):
        super().setUp()
        from omni import web

        self.web = web
        with store._db() as conn:
            conn.execute("UPDATE users SET is_admin=1 WHERE id=?", (self.uid2,))
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.httpd.server_address[:2]
        self.base = f"http://{host}:{port}"
        self.opener = urllib.request.build_opener(_NoRedirect)
        web._login_fails.clear()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.web._login_fails.clear()
        super().tearDown()

    def req(self, method, path, body=None, cookie=None, csrf=True):
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if cookie:
            headers["Cookie"] = cookie
        if method == "POST" and csrf:
            headers["X-Requested-With"] = "omni"
        r = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(r, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    @staticmethod
    def j(raw: bytes) -> dict:
        return json.loads(raw.decode("utf-8"))

    def login(self, username: str, password: str) -> str:
        code, hdrs, raw = self.req(
            "POST", "/api/auth/login", {"username": username, "password": password}, csrf=False
        )
        self.assertEqual(code, 200, raw)
        return hdrs["Set-Cookie"].split(";", 1)[0]

    def _wait_run(self, cid: str, run_id: str, cookie: str, timeout: float = 20.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            code, _, raw = self.req("GET", f"/api/canvases/{cid}/runs/{run_id}", cookie=cookie)
            self.assertEqual(code, 200, raw)
            data = self.j(raw)
            if data["run"]["status"] != "running":
                return data
            time.sleep(0.05)
        self.fail("画布运行超时")

    def test_canvas_web_flow(self):
        cookie = self.login("alice", "password12")
        # 模板库与契约
        code, _, raw = self.req("GET", "/api/templates", cookie=cookie)
        self.assertEqual(code, 200)
        self.assertIn("short_drama_two_shots", [t["id"] for t in self.j(raw)["templates"]])
        code, _, raw = self.req("GET", "/api/templates/short_drama_two_shots", cookie=cookie)
        self.assertEqual(code, 200)
        self.assertIn("graph", self.j(raw)["template"])
        code, _, raw = self.req("GET", "/api/contracts", cookie=cookie)
        self.assertIn("video_canvas", [c["id"] for c in self.j(raw)["contracts"]])
        # 组件能力附带端口与参数描述，供画布界面渲染端口与检查器表单
        code, _, raw = self.req("GET", "/api/caps?kind=component", cookie=cookie)
        self.assertEqual(code, 200)
        caps = {c["name"]: c for c in self.j(raw)["capabilities"]}
        self.assertIn("dashscope_i2v", caps)
        self.assertEqual([p["name"] for p in caps["dashscope_i2v"]["ports"]["inputs"]], ["img", "prompt"])
        self.assertEqual(caps["dashscope_i2v"]["ports"]["outputs"][0]["type"], "video")
        self.assertIn("prompt", [x["name"] for x in caps["dashscope_i2v"]["inputs"]])

        # 从整片模板新建画布
        code, _, raw = self.req(
            "POST", "/api/canvases",
            {
                "title": "网页两镜短片",
                "template": "short_drama_two_shots",
                "values": {"shot1_prompt": "镜头一：雨夜街头", "shot2_prompt": "镜头二：霓虹灯下", "narration": "第一句旁白"},
            },
            cookie=cookie,
        )
        self.assertEqual(code, 201, raw)
        data = self.j(raw)
        cid = data["canvas"]["id"]
        self.assertEqual(data["canvas"]["template_id"], "short_drama_two_shots")
        self.assertTrue(data["validation"]["ok"], data["validation"])
        self.assertEqual(
            sorted(data["state"]["dirty"]),
            sorted(["shot1_t2i", "shot1_i2v", "shot2_t2i", "shot2_i2v", "voice", "final"]),
        )
        self.assertEqual(data["state"]["nodes"]["final"]["state"], "dirty")

        # 未带请求校验头 → 403
        code, _, _ = self.req("POST", f"/api/canvases/{cid}/apply", {"ops": []}, cookie=cookie, csrf=False)
        self.assertEqual(code, 403)
        # 旧 base_version → 409
        code, _, raw = self.req(
            "POST", f"/api/canvases/{cid}/apply",
            {"base_version": 99, "ops": [{"op": "set_title", "title": "x"}]},
            cookie=cookie,
        )
        self.assertEqual(code, 409, raw)
        self.assertEqual(self.j(raw)["code"], "version_conflict")
        # 正常 apply：把成片输出指到临时目录
        code, _, raw = self.req(
            "POST", f"/api/canvases/{cid}/apply",
            {
                "base_version": 1,
                "ops": [{"op": "update_node", "id": "final", "set_params": {"out": str(self.tmp / "web_out.mp4")}}],
                "note": "输出到临时目录",
            },
            cookie=cookie,
        )
        self.assertEqual(code, 200, raw)
        ap = self.j(raw)
        self.assertTrue(ap["changed"])
        self.assertEqual(ap["version"], 2)
        self.assertTrue(ap["validation"]["ok"])
        self.assertEqual(ap["state"]["nodes"]["final"]["state"], "dirty")

        code, _, raw = self.req("GET", f"/api/canvases/{cid}", cookie=cookie)
        self.assertEqual(code, 200)
        self.assertEqual(self.j(raw)["canvas"]["version"], 2)
        code, _, raw = self.req("GET", f"/api/canvases/{cid}/versions", cookie=cookie)
        self.assertEqual([v["version"] for v in self.j(raw)["versions"]], [2, 1])
        code, _, raw = self.req("POST", f"/api/canvases/{cid}/validate", {}, cookie=cookie)
        self.assertEqual(code, 200)
        self.assertTrue(self.j(raw)["validation"]["ok"])

        # 版本 diff：v1 → v2 只有 final 节点的 params.out 变化（P4）
        code, _, raw = self.req("GET", f"/api/canvases/{cid}/diff?from=1&to=2", cookie=cookie)
        self.assertEqual(code, 200, raw)
        diff = self.j(raw)["diff"]
        self.assertEqual(diff["from_version"], 1)
        self.assertEqual(diff["to_version"], 2)
        self.assertEqual(diff["summary"]["nodes_added"], 0)
        self.assertEqual(diff["summary"]["nodes_removed"], 0)
        self.assertEqual(diff["summary"]["nodes_changed"], 1)
        self.assertEqual(len(diff["nodes"]["changed"]), 1)
        ch = diff["nodes"]["changed"][0]
        self.assertEqual(ch["id"], "final")
        self.assertEqual([c["field"] for c in ch["changes"]], ["params.out"])
        self.assertEqual(ch["changes"][0]["old"], "data/workspace/output/short_drama.mp4")
        self.assertEqual(ch["changes"][0]["new"], str(self.tmp / "web_out.mp4"))
        self.assertTrue(any("final" in line for line in diff["text"]))
        # 缺少 from/to → 400；from=0 与空图对比（v1 全部是新增）
        code, _, _ = self.req("GET", f"/api/canvases/{cid}/diff", cookie=cookie)
        self.assertEqual(code, 400)
        code, _, raw = self.req("GET", f"/api/canvases/{cid}/diff?from=0&to=1", cookie=cookie)
        self.assertEqual(code, 200, raw)
        d0 = self.j(raw)["diff"]
        self.assertGreaterEqual(d0["summary"]["nodes_added"], 5)
        self.assertEqual(d0["summary"]["nodes_changed"], 0)

        # 端口类型词表：内置类型齐全且有 base 字段
        code, _, raw = self.req("GET", "/api/port-types", cookie=cookie)
        self.assertEqual(code, 200, raw)
        pts = {t["name"]: t for t in self.j(raw)["port_types"]}
        for nm in ("text", "image", "video", "audio", "any"):
            self.assertIn(nm, pts)
        self.assertEqual(pts["video"]["source"], "builtin")
        self.assertEqual(pts["video"]["base"], "")

        # 只跑配音节点（后台线程），轮询到完成
        code, _, raw = self.req(
            "POST", f"/api/canvases/{cid}/run",
            {"scope": "nodes", "node_ids": ["voice"], "force": True},
            cookie=cookie,
        )
        self.assertEqual(code, 202, raw)
        started = self.j(raw)
        run_id = started["run"]["run_id"]
        self.assertEqual(started["plan"]["targets"], ["voice"])
        run = self._wait_run(cid, run_id, cookie)
        self.assertEqual(run["run"]["status"], "done", run)
        self.assertEqual(run["run"]["calls"], 1)
        self.assertEqual(run["nodes"][0]["node_id"], "voice")
        self.assertEqual(self.provider.calls, {"t2i": 0, "i2v": 0, "tts": 1})

        code, _, raw = self.req("GET", f"/api/canvases/{cid}/runs", cookie=cookie)
        self.assertEqual([r["run_id"] for r in self.j(raw)["runs"]], [run_id])
        code, _, raw = self.req("GET", "/api/canvases", cookie=cookie)
        self.assertIn(cid, [c["id"] for c in self.j(raw)["canvases"]])

        # 存为个人模板；非管理员发布 403；管理员发布含命令组件的模板 400
        code, _, raw = self.req("POST", f"/api/canvases/{cid}/to-template", {"name": "网页两镜模板"}, cookie=cookie)
        self.assertEqual(code, 200, raw)
        tpl = self.j(raw)["template"]
        self.assertEqual(tpl["scope"], "personal")
        code, _, raw = self.req("POST", f"/api/templates/{tpl['id']}/publish", {}, cookie=cookie)
        self.assertEqual(code, 403, raw)
        bob = self.login("bob", "password12")
        code, _, raw = self.req("POST", f"/api/templates/{tpl['id']}/publish", {}, cookie=bob)
        self.assertEqual(code, 400, raw)
        self.assertIn("命令类能力", self.j(raw)["error"])

        # 跨用户访问画布一律 404（管理员也不例外）
        code, _, _ = self.req("GET", f"/api/canvases/{cid}", cookie=bob)
        self.assertEqual(code, 404)
        code, _, _ = self.req(
            "POST", f"/api/canvases/{cid}/apply", {"ops": [{"op": "set_title", "title": "hack"}]}, cookie=bob
        )
        self.assertEqual(code, 404)
        code, _, _ = self.req("GET", f"/api/canvases/{cid}/runs/{run_id}", cookie=bob)
        self.assertEqual(code, 404)
        code, _, _ = self.req("GET", f"/api/canvases/{cid}/diff?from=1&to=2", cookie=bob)
        self.assertEqual(code, 404)

        # 回滚到 v1
        code, _, raw = self.req("POST", f"/api/canvases/{cid}/rollback", {"version": 1}, cookie=cookie)
        self.assertEqual(code, 200, raw)
        self.assertEqual(self.j(raw)["version"], 3)
        # 删除
        code, _, raw = self.req("POST", f"/api/canvases/{cid}/delete", {}, cookie=cookie)
        self.assertEqual(code, 200)
        code, _, _ = self.req("GET", f"/api/canvases/{cid}", cookie=cookie)
        self.assertEqual(code, 404)

    def test_background_run_status_stays_running_until_all_layers_done(self):
        """回归：分层执行时中间层的进度刷新不得把整次运行提前标成 done。"""
        cookie = self.login("alice", "password12")
        code, _, raw = self.req(
            "POST", "/api/canvases",
            {
                "title": "后台状态",
                "template": "short_drama_two_shots",
                "values": {
                    "shot1_prompt": "镜头一：a",
                    "shot2_prompt": "镜头二：b",
                    "narration": "旁白",
                    "filename": "bg.mp4",
                },
            },
            cookie=cookie,
        )
        self.assertEqual(code, 201, raw)
        cid = self.j(raw)["canvas"]["id"]
        code, _, raw = self.req(
            "POST", f"/api/canvases/{cid}/apply",
            {
                "base_version": 1,
                "ops": [{"op": "update_node", "id": "final", "set_params": {"out": str(self.tmp / "bg_out.mp4")}}],
            },
            cookie=cookie,
        )
        self.assertEqual(code, 200, raw)
        orig = invoke.invoke_component

        def slow(*args, **kwargs):
            time.sleep(0.12)
            return orig(*args, **kwargs)

        invoke.invoke_component = slow
        try:
            code, _, raw = self.req("POST", f"/api/canvases/{cid}/run", {"scope": "all"}, cookie=cookie)
            self.assertEqual(code, 202, raw)
            run_id = self.j(raw)["run"]["run_id"]
            deadline = time.time() + 30
            final = None
            while time.time() < deadline:
                code, _, raw = self.req("GET", f"/api/canvases/{cid}/runs/{run_id}", cookie=cookie)
                self.assertEqual(code, 200, raw)
                data = self.j(raw)
                r = data["run"]
                if r["status"] != "running":
                    # 一旦出现非 running 状态，必须是全部层执行完的最终态
                    self.assertEqual(r["status"], "done", r)
                    self.assertEqual(r["done"], r["total"], r)
                    final = data
                    break
                time.sleep(0.02)
            self.assertIsNotNone(final, "运行超时")
            self.assertEqual(final["run"]["done"], 6)
            self.assertEqual(len(final["nodes"]), 6)
        finally:
            invoke.invoke_component = orig

    def test_run_blocked_on_structure_error(self):
        cookie = self.login("alice", "password12")
        code, _, raw = self.req(
            "POST", "/api/canvases",
            {
                "title": "非法图",
                "template": "short_drama_two_shots",
                "values": {"shot1_prompt": "镜头一：a", "shot2_prompt": "镜头二：b", "narration": "第一句"},
            },
            cookie=cookie,
        )
        self.assertEqual(code, 201, raw)
        cid = self.j(raw)["canvas"]["id"]
        # 加一条反向边形成环（草稿允许保存）
        code, _, raw = self.req(
            "POST", f"/api/canvases/{cid}/apply",
            {"ops": [{"op": "add_edge", "id": "e_cyc", "from": ["shot1_i2v", "video"], "to": ["shot1_t2i", "prompt"]}]},
            cookie=cookie,
        )
        self.assertEqual(code, 200, raw)
        self.assertFalse(self.j(raw)["validation"]["ok"])
        code, _, raw = self.req("POST", f"/api/canvases/{cid}/run", {"scope": "all"}, cookie=cookie)
        self.assertEqual(code, 400, raw)
        body = self.j(raw)
        self.assertIn("校验未通过", body["error"])
        self.assertIn("structure.cycle", [f["code"] for f in body["validation"]["findings"]])
        self.assertEqual(self.provider.calls, {"t2i": 0, "i2v": 0, "tts": 0})
        self.assertEqual(graph_runner.list_runs(cid, self.uid), [])


class TestCanvasCLI(RunnerBase):
    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["OMNI_DATA_DIR"] = str(cfg.DATA_DIR)
        env["OMNI_CONFIG_DIR"] = str(cfg.CONFIG_DIR)
        return subprocess.run(
            [sys.executable, "-m", "omni", *args], cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120
        )

    def test_cli_plan_apply_run(self):
        cid = self.make_canvas()
        plan = self.run_cli("canvas", "plan", cid, "--owner", "alice", "--json")
        self.assertEqual(plan.returncode, 0, plan.stderr)
        p = json.loads(plan.stdout)
        self.assertEqual(len(p["dirty"]), 6)
        self.assertEqual(p["layers"][0], ["shot1_t2i", "shot2_t2i", "voice"])
        ops_file = self.tmp / "ops.json"
        ops_file.write_text(
            json.dumps({"ops": [{"op": "set_title", "title": "CLI 改名"}]}), encoding="utf-8"
        )
        ap = self.run_cli(
            "canvas", "apply", cid, "--ops", str(ops_file), "--expected-version", "2", "--owner", "alice", "--json"
        )
        self.assertEqual(ap.returncode, 0, ap.stderr)
        self.assertTrue(json.loads(ap.stdout)["changed"])
        run = self.run_cli(
            "canvas", "run", cid, "--scope", "nodes", "--node", "voice", "--force", "--owner", "alice", "--json"
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        data = json.loads(run.stdout)
        self.assertEqual(data["run"]["status"], "done")
        self.assertEqual(data["run"]["calls"], 1)
        self.assertEqual(self.provider.calls["tts"], 1)


if __name__ == "__main__":
    unittest.main()
