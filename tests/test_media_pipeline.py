"""媒体生成到成片合成全链路离线测试（模拟 DashScope 协议，真实 FFmpeg 编码，不联网、不扣费）。"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from omni import capabilities as C
from omni import config as cfg
from omni import invoke, orchestrator, providers, store

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import register_media_components as R  # noqa: E402

FFMPEG = R.DEFAULT_FFMPEG if Path(R.DEFAULT_FFMPEG).is_file() else (shutil.which("ffmpeg") or R.DEFAULT_FFMPEG)


def _gen_media(tmp: Path) -> dict[str, bytes]:
    def run(args):
        cp = subprocess.run([FFMPEG, "-y", "-hide_banner", "-loglevel", "error"] + args, capture_output=True, timeout=60)
        if cp.returncode != 0:
            raise RuntimeError(cp.stderr.decode("utf-8", "replace"))

    img1 = tmp / "img1.png"
    img2 = tmp / "img2.png"
    clip = tmp / "clip.mp4"
    v1 = tmp / "v1.wav"
    v2 = tmp / "v2.wav"
    run(["-f", "lavfi", "-i", "testsrc2=size=480x854:duration=1", "-frames:v", "1", str(img1)])
    run(["-f", "lavfi", "-i", "testsrc2=size=480x854:duration=1", "-vf", "hue=h=90", "-frames:v", "1", str(img2)])
    run(["-f", "lavfi", "-i", "testsrc2=size=480x854:rate=24:duration=2.5", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip)])
    run(["-f", "lavfi", "-i", "sine=frequency=440:duration=3.2", "-c:a", "pcm_s16le", str(v1)])
    run(["-f", "lavfi", "-i", "sine=frequency=660:duration=4.0", "-c:a", "pcm_s16le", str(v2)])
    return {
        "img1": img1.read_bytes(), "img2": img2.read_bytes(), "clip": clip.read_bytes(),
        "v1": v1.read_bytes(), "v2": v2.read_bytes(),
    }


@unittest.skipUnless(os.path.isfile(FFMPEG), f"ffmpeg not found at {FFMPEG}")
class TestMediaPipelineOffline(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omni_mediapipe_"))
        self._old = (cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR)
        self._old_key = os.environ.get("DASHSCOPE_API_KEY")
        os.environ["DASHSCOPE_API_KEY"] = "offline-dummy-key"
        cfg.DATA_DIR = self.tmp / "data"
        cfg.DB_PATH = cfg.DATA_DIR / "omni.db"
        cfg.BLOB_DIR = cfg.DATA_DIR / "blobs"
        store.init_db()
        self.media = _gen_media(self.tmp)
        self.i2v_requests = []
        self.tasks_polled = {}

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _json(self, obj):
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                p = urlsplit(self.path).path
                if p.endswith("/multimodal-generation/generation"):
                    if body.get("model") == "qwen3-tts-flash":
                        url = f"{outer.base}/media/v1.wav" if "第一句" in body["input"]["text"] else f"{outer.base}/media/v2.wav"
                        self._json({"output": {"audio": {"url": url}}, "request_id": "req_tts"})
                    else:
                        url = f"{outer.base}/media/img1.png" if "镜头一" in body["input"]["messages"][0]["content"][0]["text"] else f"{outer.base}/media/img2.png"
                        self._json({"output": {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": [{"image": url}]}}]}})
                    return
                if p.endswith("/video-generation/video-synthesis"):
                    outer.i2v_requests.append(body)
                    tid = f"task-{len(outer.i2v_requests)}"
                    outer.tasks_polled[tid] = 0
                    self._json({"output": {"task_id": tid, "task_status": "PENDING"}, "request_id": "req_v"})
                    return
                self.send_response(404)
                self.end_headers()

            def do_GET(self):  # noqa: N802
                p = urlsplit(self.path).path
                if p.startswith("/api/v1/tasks/"):
                    tid = p.rsplit("/", 1)[1]
                    outer.tasks_polled[tid] = outer.tasks_polled.get(tid, 0) + 1
                    if outer.tasks_polled[tid] < 2:
                        self._json({"output": {"task_id": tid, "task_status": "RUNNING"}})
                    else:
                        self._json({"output": {"task_id": tid, "task_status": "SUCCEEDED", "video_url": f"{outer.base}/media/clip.mp4"}})
                    return
                if p.startswith("/media/"):
                    key = p[len("/media/"):-4]
                    raw = outer.media.get(key, b"")
                    ctype = "video/mp4" if key == "clip" else ("image/png" if key.startswith("img") else "audio/wav")
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR = self._old
        if self._old_key is None:
            os.environ.pop("DASHSCOPE_API_KEY", None)
        else:
            os.environ["DASHSCOPE_API_KEY"] = self._old_key
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_full_chain_t2i_i2v_tts_compose_deliver(self):
        from omni.config import ModelSpec, Registry

        reg = Registry(
            tiers={k: ModelSpec(k, "fake", "m") for k in ("strong", "mid", "weak")},
            providers={"fake": {"base_url": "http://127.0.0.1:1", "api_key_env": ""}},
        )
        specs = R.build_specs(base_url=self.base, ffmpeg=FFMPEG)
        specs["dashscope_i2v"][1]["poll"]["interval"] = 0.05
        for name, (summary, spec) in specs.items():
            C.save_capability("component", name, spec=spec, summary=summary, status="active")

        step_state = {"n": 0}

        def complete(registry, tier, messages, temperature=0.7, **kw):
            sysmsg = messages[0]["content"]
            if "orchestrator（oct）" not in sysmsg:
                return providers.ChatResult(text='{"score": 8, "reason": "ok"}', model="fake/m", prompt_tokens=5, completion_tokens=5)
            step_state["n"] += 1
            ctx_text = messages[1]["content"]
            if step_state["n"] > 25:
                raise RuntimeError("fake LLM exceeded 25 steps, prompt tail:\n" + ctx_text[-3000:])
            by_comp: dict[str, list[str]] = {}
            for comp_name, aid in re.findall(r"call (\w+) → (a_\w+)", ctx_text):
                by_comp.setdefault(comp_name, []).append(aid)
            images = by_comp.get("dashscope_t2i", [])
            videos = by_comp.get("dashscope_i2v", [])
            audios = by_comp.get("dashscope_tts", [])
            composed = by_comp.get("compose_shots", [])

            if len(images) < 2:
                idx = len(images) + 1
                action = {"action": "call", "name": "dashscope_t2i", "args": {"prompt": f"镜头{'一' if idx == 1 else '二'}画面"}, "reason": "生成分镜图"}
            elif len(videos) < 2:
                idx = len(videos)
                action = {"action": "call", "name": "dashscope_i2v", "args": {"img": images[idx], "prompt": "镜头缓慢推近"}, "reason": "图生视频"}
            elif len(audios) < 2:
                idx = len(audios) + 1
                action = {"action": "call", "name": "dashscope_tts", "args": {"text": f"第{'一' if idx == 1 else '二'}句对白"}, "reason": "配音"}
            elif not composed:
                manifest = {
                    "shots": [
                        {"video": videos[0], "audio": audios[0], "subtitle": "第一句对白"},
                        {"video": videos[1], "audio": audios[1], "subtitle": "第二句对白"},
                    ]
                }
                action = {"action": "call", "name": "compose_shots", "args": {"manifest": json.dumps(manifest, ensure_ascii=False), "out": str(self.tmp / "final.mp4")}, "reason": "合成"}
            else:
                action = {"action": "deliver", "reason": "交付短片"}
            return providers.ChatResult(text=json.dumps(action, ensure_ascii=False), model="fake/m", prompt_tokens=10, completion_tokens=5)

        res = orchestrator.run(
            "生成两镜头测试短片", "quick", budget_tokens=20000, registry=reg,
            policy=cfg.load_policy(), roles=cfg.load_roles(), complete=complete, async_sidecar=False,
        )
        self.assertEqual(res.status, "done", res)
        final = store.get_asset(res.artifact_asset_id)
        self.assertEqual(final["type"], "video")
        self.assertEqual(final["meta"]["media_type"], "video")
        self.assertTrue(final["meta"]["mime"].startswith("video/mp4"), final["meta"])

        mp4_path = Path(invoke.materialize_asset(res.artifact_asset_id))
        self.assertGreater(mp4_path.stat().st_size, 20000)

        # 用 ffmpeg 实测成片时长：两段 2.5s 视频被更长配音（3.2s / 4.0s）拉长，总时长约 7.2s
        cp = subprocess.run([FFMPEG, "-hide_banner", "-i", str(mp4_path)], capture_output=True, text=True)
        m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", cp.stderr)
        self.assertIsNotNone(m, cp.stderr[-500:])
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        self.assertAlmostEqual(dur, 7.2, delta=0.5, msg=f"unexpected composed duration: {dur}")

        # 验证 i2v 收到的 img_url 是参考图的 data URI（跨组件传图链路打通）
        self.assertEqual(len(self.i2v_requests), 2)
        for r in self.i2v_requests:
            data_uri = r["input"]["img_url"]
            self.assertTrue(data_uri.startswith("data:image/png;base64,"), data_uri[:40])
            raw = base64.b64decode(data_uri.split(",", 1)[1])
            self.assertTrue(raw.startswith(b"\x89PNG"), "decoded img_url must be real PNG")
            self.assertIs(r["parameters"]["prompt_extend"], False)

        # 字幕入库并可下载文本
        subs = [a for a in store.list_task_assets(res.task_id) if (a["meta"] or {}).get("kind") == "subtitle"]
        self.assertEqual(len(subs), 1)
        self.assertIn("第一句对白", store.asset_text(subs[0]["id"]))
        self.assertIn("第二句对白", store.asset_text(subs[0]["id"]))

        # 成片查询接口字段与前端播放器匹配（artifact.media == video，text 是占位说明而非二进制）
        from omni import web
        detail = web.task_detail(res.task_id)
        self.assertEqual(detail["artifact"]["media"], "video")
        self.assertTrue(detail["artifact"]["raw_url"].endswith("/raw"))
        self.assertTrue(detail["artifact"]["text"].startswith("[video 素材"))


if __name__ == "__main__":
    unittest.main()
