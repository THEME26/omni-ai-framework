"""组件调用运行时与 oct call 动作测试（本地回环 HTTP，不联网）。"""
from __future__ import annotations

import base64
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from omni import capabilities as C
from omni import config as cfg
from omni import invoke, kernel, orchestrator, providers, store
from omni.config import ModelSpec, Registry

REG = Registry(
    tiers={
        "strong": ModelSpec("strong", "fake", "m-strong"),
        "mid": ModelSpec("mid", "fake", "m-mid"),
        "weak": ModelSpec("weak", "fake", "m-weak"),
    },
    providers={"fake": {"base_url": "http://127.0.0.1:1", "api_key_env": ""}},
)

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"fake-image-body"
MP3_BYTES = b"ID3fake-audio-body"
MP4_BYTES = b"\x00\x00\x00\x18ftypmp42fake-video"
B64_BYTES = b"\xff\xd8\xff\xe0fake-jpeg"


class _Stub(BaseHTTPRequestHandler):
    poll_hits = 0

    def log_message(self, fmt, *args):  # noqa: A003
        return

    def _json(self, code: int, obj) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _raw(self, data: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _base(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def do_GET(self):  # noqa: N802
        parts = urlsplit(self.path)
        qs = parse_qs(parts.query)
        if parts.path == "/search":
            q = (qs.get("q") or [""])[0]
            limit = (qs.get("limit") or [""])[0]
            auth = self.headers.get("Authorization", "")
            self._json(200, {"debug": {"q": q, "limit": limit, "auth": auth}, "items": [q, limit, auth]})
            return
        if parts.path == "/image":
            self._raw(PNG_BYTES, "image/png", {"Content-Disposition": 'inline; filename="cat.png"'})
            return
        if parts.path == "/file.mp3":
            self._raw(MP3_BYTES, "audio/mpeg")
            return
        if parts.path == "/v.mp4":
            self._raw(MP4_BYTES, "video/mp4")
            return
        if parts.path == "/media-url":
            self._json(200, {"data": [{"url": self._base() + "/file.mp3"}]})
            return
        if parts.path == "/b64":
            self._json(200, {"b64_json": base64.b64encode(B64_BYTES).decode()})
            return
        if parts.path == "/jobs/j1":
            _Stub.poll_hits += 1
            if _Stub.poll_hits < 2:
                self._json(200, {"id": "j1", "status": "running"})
            else:
                self._json(200, {"id": "j1", "status": "succeeded", "result": {"video_url": self._base() + "/v.mp4"}})
            return
        if parts.path == "/jobs/fail":
            self._json(200, {"id": "j1", "status": "failed", "error": "bad prompt"})
            return
        if parts.path == "/fail":
            self._json(500, {"error": "boom"})
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        parts = urlsplit(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)
        if parts.path == "/echo":
            try:
                body = json.loads(raw.decode("utf-8"))
            except Exception:
                body = raw.decode("utf-8", "replace")
            self._json(200, {
                "got": body,
                "content_type": self.headers.get("Content-Type", ""),
                "token": self.headers.get("X-Token", ""),
            })
            return
        if parts.path == "/form":
            form = {k: v[0] for k, v in parse_qs(raw.decode("utf-8")).items()}
            self._json(200, {"form": form, "content_type": self.headers.get("Content-Type", "")})
            return
        if parts.path == "/jobs":
            _Stub.poll_hits = 0
            self._json(200, {"id": "j1", "status": "queued"})
            return
        self._json(404, {"error": "not found"})


class StubServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        host, port = cls.httpd.server_address[:2]
        cls.base = f"http://{host}:{port}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()


class Base(StubServer):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omni_invoke_"))
        self._old = (cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR)
        cfg.DATA_DIR = self.tmp / "data"
        cfg.DB_PATH = cfg.DATA_DIR / "t.db"
        cfg.BLOB_DIR = cfg.DATA_DIR / "blobs"
        store.init_db()
        self._env_old = os.environ.get("OMNI_TEST_KEY")
        os.environ["OMNI_TEST_KEY"] = "secret123"

    def tearDown(self):
        cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR = self._old
        if self._env_old is None:
            os.environ.pop("OMNI_TEST_KEY", None)
        else:
            os.environ["OMNI_TEST_KEY"] = self._env_old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def comp(self, name: str, spec: dict) -> dict:
        return C.save_capability("component", name, spec=spec, summary="测试组件")


class TestHttpInvoke(Base):
    def test_search_get_params_env_and_response_path(self):
        cap = self.comp("search", {
            "type": "http", "method": "GET", "url": self.base + "/search",
            "headers": {"Authorization": "Bearer {{env.OMNI_TEST_KEY}}"},
            "params": {"q": "{{query}}", "limit": "{{limit}}"},
            "inputs": {"query": {"required": True, "description": "搜索词"}, "limit": {"default": 3}},
            "response": {"path": "items"},
        })
        res = invoke.invoke_component(cap, {"query": "omni"})
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], 200)
        items = json.loads(res["text"])
        self.assertEqual(items[0], "omni")
        self.assertEqual(items[1], "3")
        self.assertEqual(items[2], "Bearer secret123")

        with self.assertRaises(invoke.InvokeError):
            invoke.invoke_component(cap, {})

    def test_missing_env_and_non_dict_args(self):
        cap = self.comp("envcomp", {"type": "http", "url": self.base + "/search",
                                    "headers": {"Authorization": "Bearer {{env.NO_SUCH_OMNI_VAR}}"}})
        with self.assertRaises(invoke.InvokeError) as cm:
            invoke.invoke_component(cap, {})
        self.assertIn("缺少环境变量", str(cm.exception))
        with self.assertRaises(invoke.InvokeError):
            invoke.invoke_component(cap, ["bad"])  # type: ignore[arg-type]

    def test_post_json_body_typed_and_headers(self):
        cap = self.comp("echo", {
            "type": "http", "method": "POST", "url": self.base + "/echo",
            "headers": {"X-Token": "{{env.OMNI_TEST_KEY}}"},
            "body": {"query": "{{query}}", "limit": "{{limit}}", "nested": {"tag": "{{tag}}"}},
            "inputs": {"query": "查询词", "limit": "条数", "tag": "标签"},
        })
        res = invoke.invoke_component(cap, {"query": "电影", "limit": 5, "tag": "a"})
        obj = json.loads(res["text"])
        self.assertEqual(obj["got"], {"query": "电影", "limit": 5, "nested": {"tag": "a"}})
        self.assertEqual(obj["token"], "secret123")
        self.assertIn("application/json", obj["content_type"])

    def test_post_form_body(self):
        cap = self.comp("form", {
            "type": "http", "method": "POST", "url": self.base + "/form",
            "body_type": "form", "body": {"q": "{{q}}", "n": "{{n}}"},
        })
        res = invoke.invoke_component(cap, {"q": "你好", "n": 2})
        obj = json.loads(res["text"])
        self.assertEqual(obj["form"], {"q": "你好", "n": "2"})
        self.assertIn("x-www-form-urlencoded", obj["content_type"])

    def test_raw_text_response_and_http_error(self):
        cap = self.comp("fail", {"type": "http", "url": self.base + "/fail"})
        with self.assertRaises(invoke.InvokeError) as cm:
            invoke.invoke_component(cap, {})
        self.assertIn("HTTP 500", str(cm.exception))
        self.assertIn("boom", str(cm.exception))

    def test_url_scheme_rejected_after_render(self):
        cap = self.comp("badurl", {"type": "http", "url": "{{u}}"})
        with self.assertRaises(invoke.InvokeError):
            invoke.invoke_component(cap, {"u": "file:///etc/passwd"})

    def test_query_alias_and_enum_validation(self):
        cap = self.comp("enum", {
            "type": "http", "url": self.base + "/search", "query": {"q": "{{q}}"},
            "inputs": {"q": {"required": True, "enum": ["a", "b"]}},
        })
        with self.assertRaises(invoke.InvokeError):
            invoke.invoke_component(cap, {"q": "c"})
        res = invoke.invoke_component(cap, {"q": "a"})
        self.assertIn("a", res["text"])


class TestMediaAndPoll(Base):
    def test_direct_binary_image_saved_as_asset(self):
        cap = self.comp("img", {"type": "http", "url": self.base + "/image"})
        res = invoke.invoke_component(cap, {})
        self.assertEqual(res["media"]["type"], "image")
        self.assertEqual(res["media"]["filename"], "cat.png")
        self.assertEqual(res["media"]["mime"], "image/png")
        self.assertEqual(store.asset_bytes(res["asset_id"]), PNG_BYTES)
        a = store.get_asset(res["asset_id"])
        self.assertEqual(a["type"], "image")
        self.assertEqual(a["meta"]["kind"], "media")
        self.assertTrue(store.asset_text(res["asset_id"]).startswith("[image 素材"))

    def test_media_url_download_via_response_media_path(self):
        cap = self.comp("audio", {
            "type": "http", "url": self.base + "/media-url",
            "response": {"media_path": "data.0.url", "media_type": "audio"},
        })
        res = invoke.invoke_component(cap, {})
        self.assertEqual(res["media"]["type"], "audio")
        self.assertEqual(res["media"]["filename"], "file.mp3")
        self.assertEqual(store.asset_bytes(res["asset_id"]), MP3_BYTES)

    def test_base64_media_with_filename(self):
        cap = self.comp("b64", {
            "type": "http", "url": self.base + "/b64",
            "response": {"media_path": "b64_json", "media_type": "image", "filename": "out.jpg"},
        })
        res = invoke.invoke_component(cap, {})
        self.assertEqual(store.asset_bytes(res["asset_id"]), B64_BYTES)
        self.assertEqual(res["media"]["filename"], "out.jpg")
        self.assertTrue(store.asset_bytes(res["asset_id"]))

    def test_async_poll_video_generation(self):
        cap = self.comp("video", {
            "type": "http", "method": "POST", "url": self.base + "/jobs",
            "body": {"prompt": "{{prompt}}"},
            "inputs": {"prompt": {"required": True}},
            "poll": {
                "url": self.base + "/jobs/{{response.id}}",
                "status_path": "status", "done": ["succeeded"], "failed": ["failed"],
                "result_path": "result", "interval": 0.05, "max_wait": 2,
            },
            "response": {"media_path": "video_url", "media_type": "video", "filename": "out.mp4"},
        })
        res = invoke.invoke_component(cap, {"prompt": "一只猫"})
        self.assertEqual(res["media"]["type"], "video")
        self.assertEqual(res["media"]["filename"], "out.mp4")
        self.assertEqual(store.asset_bytes(res["asset_id"]), MP4_BYTES)
        self.assertGreaterEqual(_Stub.poll_hits, 2)

    def test_async_poll_failed_status_raises(self):
        cap = self.comp("videofail", {
            "type": "http", "method": "POST", "url": self.base + "/jobs",
            "poll": {
                "url": self.base + "/jobs/{{response.id}}",
                "status_path": "status", "done": ["succeeded"], "failed": ["failed"],
                "interval": 0.02, "max_wait": 1,
            },
        })
        # 迫使初始 id 指向失败任务
        cap["spec"]["url"] = self.base + "/jobs"
        cap["spec"]["poll"]["url"] = self.base + "/jobs/fail"
        with self.assertRaises(invoke.InvokeError) as cm:
            invoke.invoke_component(cap, {})
        self.assertIn("失败", str(cm.exception))


class TestPromptCommand(Base):
    def test_prompt_component_renders_args(self):
        cap = self.comp("summary", {"type": "prompt", "template": "总结 {{text}}，重点 {{focus}}",
                                    "inputs": {"text": {"required": True}, "focus": {"default": "结论"}}})
        res = invoke.invoke_component(cap, {"text": "一段内容"})
        self.assertEqual(res["text"], "总结 一段内容，重点 结论")
        with self.assertRaises(invoke.InvokeError):
            invoke.invoke_component(cap, {})

    def test_command_component_and_nonzero_error(self):
        cap = self.comp("py", {"type": "command", "command": sys.executable,
                               "args": ["-c", "import sys; print('echo', sys.argv[1])", "{{who}}"]})
        res = invoke.invoke_component(cap, {"who": "omni"})
        self.assertEqual(res["text"], "echo omni")
        bad = self.comp("badcmd", {"type": "command", "command": sys.executable,
                                   "args": ["-c", "import sys; sys.stderr.write('oops'); sys.exit(2)"]})
        with self.assertRaises(invoke.InvokeError) as cm:
            invoke.invoke_component(bad, {})
        self.assertIn("退出码 2", str(cm.exception))

    def test_describe_inputs_explicit_and_inferred(self):
        cap = self.comp("desc", {
            "type": "http", "method": "POST", "url": self.base + "/echo",
            "body": {"q": "{{query}}", "k": "{{hidden}}"},
            "inputs": {"query": {"required": True, "description": "查询词"}},
        })
        items = invoke.describe_inputs(cap)
        names = [i["name"] for i in items]
        self.assertEqual(names[0], "query")
        self.assertIn("hidden", names)
        self.assertTrue(items[0]["required"])
        self.assertFalse(items[1]["explicit"])

    def test_parse_call_action(self):
        a = kernel.parse_action(json.dumps({"action": "call", "name": "搜索", "args": {"query": "x"}}))
        self.assertEqual(a.name, "call")
        self.assertEqual(a.args["name"], "搜索")
        self.assertEqual(a.args["args"], {"query": "x"})
        self.assertIsNone(kernel.parse_action('{"action":"call","name":"x","args":[1]}'))
        self.assertIsNone(kernel.parse_action('{"action":"call","args":{}}'))


class TestOctCall(Base):
    def _run(self, component_cap, script_actions):
        state = {"n": 0, "oct_users": []}

        def complete(registry, tier, messages, temperature=0.7, **kw):
            sysmsg = messages[0]["content"]
            if "orchestrator（oct）" in sysmsg:
                state["oct_users"].append(messages[1]["content"])
                idx = state["n"]
                state["n"] += 1
                if idx < len(script_actions):
                    text = json.dumps(script_actions[idx], ensure_ascii=False)
                else:
                    text = json.dumps({"action": "answer", "text": "完成", "reason": "交付"}, ensure_ascii=False)
            else:
                text = '{"score": 8, "reason": "好"}'
            return providers.ChatResult(text=text, model=f"fake/{tier}", prompt_tokens=10, completion_tokens=5)

        res = orchestrator.run(
            "用搜索组件查资料后作答", "quick", budget_tokens=4000, registry=REG,
            policy=cfg.load_policy(), roles=cfg.load_roles(), complete=complete, async_sidecar=False,
        )
        return res, state

    def test_oct_calls_component_and_uses_result(self):
        cap = self.comp("搜索", {
            "type": "http", "url": self.base + "/search",
            "params": {"q": "{{query}}"},
            "headers": {"Authorization": "Bearer {{env.OMNI_TEST_KEY}}"},
            "inputs": {"query": {"required": True, "description": "搜索词"}},
            "response": {"path": "items"},
        })
        res, state = self._run(cap, [
            {"action": "call", "name": "搜索", "args": {"query": "omni"}, "reason": "查资料"},
            {"action": "answer", "text": "已根据搜索结果完成。", "reason": "交付"},
        ])
        self.assertEqual(res.status, "done")
        self.assertEqual(res.artifact_text, "已根据搜索结果完成。")
        self.assertEqual(len(state["oct_users"]), 2)
        first, second = state["oct_users"]
        self.assertIn("可调用组件", first)
        self.assertIn("搜索词", first)
        self.assertIn("query*", first)
        self.assertIn("搜索", second)
        self.assertIn("Bearer secret123", second)  # 搜索结果素材进入下一轮上下文
        decs = store.task_decisions(res.task_id)
        calls = [d for d in decs if d["dtype"] == "call"]
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["detail"]["ok"])
        self.assertTrue(calls[0]["detail"]["asset"])

    def test_oct_call_failure_visible_then_continues(self):
        cap = self.comp("坏接口", {"type": "http", "url": self.base + "/fail"})
        res, state = self._run(cap, [
            {"action": "call", "name": "坏接口", "args": {}, "reason": "试一下"},
            {"action": "answer", "text": "接口失败，改用直接回答。", "reason": "交付"},
        ])
        self.assertEqual(res.status, "done")
        self.assertIn("HTTP 500", state["oct_users"][1])
        calls = [d for d in store.task_decisions(res.task_id) if d["dtype"] == "call"]
        self.assertEqual(len(calls), 1)
        self.assertFalse(calls[0]["detail"]["ok"])

    def test_oct_calls_image_component_and_delivers_media(self):
        cap = self.comp("画图", {"type": "http", "url": self.base + "/image"})
        res, state = self._run(cap, [
            {"action": "call", "name": "画图", "args": {}, "reason": "生成图片"},
            {"action": "deliver", "reason": "交付图片"},
        ])
        self.assertEqual(res.status, "done")
        final = store.get_asset(res.artifact_asset_id)
        self.assertEqual(final["type"], "image")
        self.assertEqual(final["meta"]["media_type"], "image")
        self.assertEqual(store.asset_bytes(res.artifact_asset_id), PNG_BYTES)
        self.assertIn("image 素材", res.artifact_text)
        self.assertIn("image 素材", state["oct_users"][1])


class TestAssetChainAndLimits(Base):
    def test_asset_modes_data_uri_path_and_source_url(self):
        aid = store.put_asset(
            PNG_BYTES, type="image", source="ai", state="已生成",
            meta={"mime": "image/png", "filename": "cat.png", "source_url": self.base + "/image"},
        )
        for mode, check in (
            ("data_uri", lambda v: v.startswith("data:image/png;base64,") and base64.b64decode(v.split(",", 1)[1]) == PNG_BYTES),
            ("path", lambda v: v.endswith(".png") and Path(v).read_bytes() == PNG_BYTES),
            ("url", lambda v: v == self.base + "/image"),
        ):
            cap = self.comp(f"echo_{mode}", {
                "type": "http", "method": "POST", "url": self.base + "/echo",
                "body": {"img": "{{img}}"},
                "inputs": {"img": {"type": "asset", "as": mode, "required": True}},
            })
            res = invoke.invoke_component(cap, {"img": aid})
            got = json.loads(res["text"])["got"]["img"]
            self.assertTrue(check(got), f"mode {mode} got unexpected value: {got[:60]}")
        desc = {d["name"]: d for d in invoke.describe_inputs(self.comp("desc_asset", {
            "type": "http", "method": "POST", "url": self.base + "/echo", "body": {"img": "{{img}}"},
            "inputs": {"img": {"type": "asset", "as": "path", "required": True}},
        }))}
        self.assertEqual(desc["img"]["type"], "asset")
        self.assertEqual(desc["img"]["as"], "path")

    def test_http_media_records_source_url_and_invalid_asset_skips_quota(self):
        img = self.comp("srcimg", {
            "type": "http", "method": "POST", "url": self.base + "/echo", "body": {"q": "1"},
            "response": {"path": "got"},
        })
        gen = self.comp("genurl", {
            "type": "http", "url": self.base + "/media-url",
            "response": {"media_path": "data.0.url", "media_type": "audio"},
        })
        res = invoke.invoke_component(gen, {})
        a = store.get_asset(res["asset_id"])
        self.assertEqual(a["meta"]["source_url"], self.base + "/file.mp3")

        limited = self.comp("limited_echo", {
            "type": "http", "method": "POST", "url": self.base + "/echo",
            "body": {"img": "{{img}}"},
            "inputs": {"img": {"type": "asset", "as": "data_uri", "required": True}},
            "max_calls_per_task": 1,
        })
        counts: dict = {}
        with self.assertRaises(invoke.InvokeError) as cm:
            invoke.invoke_component(limited, {"img": "a_missing"}, task_id="t_l", call_counts=counts)
        self.assertIn("素材不存在", str(cm.exception))
        self.assertEqual(counts, {})
        ok = invoke.invoke_component(limited, {"img": res["asset_id"]}, task_id="t_l", call_counts=counts)
        self.assertTrue(ok["ok"])
        with self.assertRaises(invoke.InvokeError) as cm2:
            invoke.invoke_component(limited, {"img": res["asset_id"]}, task_id="t_l", call_counts=counts)
        self.assertIn("上限 1", str(cm2.exception))

    def test_call_limit_without_explicit_call_counts_and_unlimited_without_task(self):
        cap = self.comp("manual_limit", {
            "type": "http", "method": "POST", "url": self.base + "/echo", "body": {"x": 1},
            "max_calls_per_task": 2,
        })
        for _ in range(3):
            self.assertTrue(invoke.invoke_component(cap, {})["ok"])
        self.assertTrue(invoke.invoke_component(cap, {}, task_id="task_u1")["ok"])
        self.assertTrue(invoke.invoke_component(cap, {}, task_id="task_u1")["ok"])
        with self.assertRaises(invoke.InvokeError):
            invoke.invoke_component(cap, {}, task_id="task_u1")

    def test_orchestrator_call_limit_enforced_with_async_sidecar(self):
        cap = self.comp("贵视频", {
            "type": "http", "url": self.base + "/image",
            "max_calls_per_task": 2,
        })
        state = {"n": 0, "oct_users": []}

        def complete(registry, tier, messages, temperature=0.7, **kw):
            if "orchestrator（oct）" in messages[0]["content"]:
                state["oct_users"].append(messages[1]["content"])
                state["n"] += 1
                if state["n"] <= 4:
                    text = json.dumps({"action": "call", "name": "贵视频", "args": {}, "reason": "生成"}, ensure_ascii=False)
                else:
                    text = json.dumps({"action": "deliver", "reason": "交付"}, ensure_ascii=False)
            else:
                text = '{"score": 8, "reason": "好"}'
            return providers.ChatResult(text=text, model=f"fake/{tier}", prompt_tokens=10, completion_tokens=5)

        res = orchestrator.run(
            "生成视频", "quick", budget_tokens=8000, registry=REG,
            policy=cfg.load_policy(), roles=cfg.load_roles(), complete=complete, async_sidecar=True,
        )
        self.assertEqual(res.status, "done")
        calls = [d for d in store.task_decisions(res.task_id) if d["dtype"] == "call"]
        oks = [d for d in calls if d["detail"].get("ok")]
        fails = [d for d in calls if not d["detail"].get("ok") and "上限 2" in (d["reason"] or "")]
        self.assertEqual(len(oks), 2, f"expected 2 successful calls, got {len(oks)}")
        self.assertEqual(len(fails), 2, f"expected 2 limit-blocked calls, got {[(d['reason']) for d in fails]}")

    def test_command_output_file_registers_media_and_json_args(self):
        work = self.tmp / "work"
        work.mkdir(parents=True, exist_ok=True)
        cap = self.comp("mkvideo", {
            "type": "command", "command": sys.executable,
            "cwd": str(work),
            "args": [
                "-c",
                "import sys,json,pathlib; d=json.loads(sys.argv[1]); pathlib.Path('out.mp4').write_bytes(bytes.fromhex(d['hex']))",
                "{{payload}}",
            ],
            "inputs": {"payload": {"required": True}},
            "output_file": "out.mp4",
        })
        payload = {"hex": MP4_BYTES.hex()}
        res = invoke.invoke_component(cap, {"payload": payload}, task_id="t_cmdvid")
        self.assertIn("asset_id", res, res)
        a = store.get_asset(res["asset_id"])
        self.assertEqual(a["type"], "video")
        self.assertEqual(a["meta"]["mime"], "video/mp4")
        self.assertEqual(a["meta"]["media_type"], "video")
        self.assertEqual(a["task_id"], "t_cmdvid")
        self.assertEqual(store.asset_bytes(res["asset_id"]), MP4_BYTES)

        miss = self.comp("missout", {
            "type": "command", "command": sys.executable, "cwd": str(work),
            "args": ["-c", "print('nothing written')"], "output_file": "never.mp4",
        })
        with self.assertRaises(invoke.InvokeError) as cm:
            invoke.invoke_component(miss, {})
        self.assertIn("未生成声明的输出文件", str(cm.exception))

    def test_new_spec_fields_validation(self):
        with self.assertRaises(ValueError):
            C.normalize_component({"type": "http", "url": "http://127.0.0.1/x", "max_calls_per_task": 0})
        with self.assertRaises(ValueError):
            C.normalize_component({"type": "http", "url": "http://127.0.0.1/x", "max_calls_per_task": 1.5})
        with self.assertRaises(ValueError):
            C.normalize_component({"type": "http", "url": "http://127.0.0.1/x", "inputs": {"i": {"as": "bad"}}})
        with self.assertRaises(ValueError):
            C.normalize_component({"type": "http", "url": "http://127.0.0.1/x", "inputs": {"i": {"as": "path"}}})
        with self.assertRaises(ValueError):
            C.normalize_component({"type": "command", "command": "x", "output_media_type": "exe"})


if __name__ == "__main__":
    unittest.main()
