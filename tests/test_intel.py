"""AI 公司动向与公告库（intel.db）：解析器、去重入库、路由隔离、接口权限与分发镜像测试（全离线）。"""
from __future__ import annotations

import gzip
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from omni import auth, config as cfg, feed, intel, store, tokens, web


MOONSHOT_MD = """---
title: 变更日志
---
> ## Documentation Index
> Fetch the complete documentation index at: https://platform.moonshot.cn/docs/llms.txt

# 变更日志

**2026年12月**

### ⚡ Kimi K3.2 Flash 模型上线

Kimi 首个 Flash 模型发布，支持 100 万 tokens 上下文窗口与原生图片、视频输入。

详见 [模型指南](https://platform.moonshot.cn/docs/guide/kimi-k3-2-flash.md)

**2026年11月**

### 联网搜索工具升级

支持更精准的网页检索，详见 [工具文档](https://platform.moonshot.cn/docs/guide/tools.md)。
"""

ZHIPU_MD = """# 模型与产品更新

## 公告通知

**2026-12-02**

GLM-5.4 模型 API 上线

💬 [**GLM-5.4**](https://docs.bigmodel.cn/cn/guide/models/glm-5.4.md)

* 支持 1M 上下文，最大输出 128K
* 推理效率显著提升

**2026-11-23**

Managed Agents 运行中引导

* 支持在 Agent 执行过程中追加指令
"""

MINIMAX_MD = """# 模型发布

## 2026 年 12 月 3 日

> [card] [MiniMax M4](https://www.minimax.cn/blog/m4)
> MiniMax 全新开源旗舰模型，1M 上下文窗口。

## 2026 年 11 月 10 日

* **海螺视频升级**：支持更长时长视频生成
"""

VOLC_MD = """# 模型发布公告

## 202612

| 提供方 | 模型 ID | 模型类型 | 版本说明 | 其它说明 |
| --- | --- | --- | --- | --- |
| 字节跳动 | [doubao-seedance-2-6-261215](https://docs.volcengine.com/docs/1) | 视频生成模型 | 新发布 | 支持长视频生成 |
| 第三方 | [other-model-261210](https://docs.volcengine.com/docs/2) | 文本模型 | 新发布 | 测试其它提供方 |
"""

SITEMAP_XML = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://www.anthropic.com/news/policy</loc><lastmod>2026-12-25T00:00:00Z</lastmod></url>
  <url><loc>https://www.anthropic.com/news/claude-new-feature</loc><lastmod>2026-12-22T00:51:34.562Z</lastmod></url>
  <url><loc>https://www.anthropic.com/careers/openings</loc><lastmod>2026-12-24T00:00:00Z</lastmod></url>
</urlset>
"""


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omni_intel_"))
        self._old = (cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR, cfg.CONFIG_DIR, cfg.WORKSPACE_DIR)
        self._old_env = (os.environ.get("OMNI_INTEL_DB"), os.environ.get("OMNI_INTEL_AUTO_SEED"),
                         os.environ.get("OMNI_INTEL_DATASETS"))
        os.environ.pop("OMNI_INTEL_DB", None)
        os.environ["OMNI_INTEL_AUTO_SEED"] = "0"
        cfg.DATA_DIR = self.tmp / "data"
        cfg.DB_PATH = cfg.DATA_DIR / "omni.db"
        cfg.BLOB_DIR = cfg.DATA_DIR / "blobs"
        cfg.WORKSPACE_DIR = cfg.DATA_DIR / "workspace"
        cfg.CONFIG_DIR = self.tmp / "config"
        cfg.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        store.init_db()
        intel.ensure_schema(seed=False)
        self.uid = auth.create_user("alice", "password12")["id"]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR, cfg.CONFIG_DIR, cfg.WORKSPACE_DIR = self._old
        for k, v in zip(("OMNI_INTEL_DB", "OMNI_INTEL_AUTO_SEED", "OMNI_INTEL_DATASETS"), self._old_env):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class TestIntelCore(Base):
    def test_schema_location_and_seed_sources(self):
        self.assertEqual(intel.db_path(), cfg.DATA_DIR / "intel.db")
        self.assertTrue(intel.db_path().exists())
        comps = intel.list_companies()
        self.assertGreaterEqual(len(comps), 18)
        self.assertIn("deepseek", {c["slug"] for c in comps})
        srcs = intel.list_sources()
        self.assertGreaterEqual(len(srcs), 15)
        self.assertTrue(any(s["kind"] == "markdown" for s in srcs))
        self.assertTrue(any(s["kind"] == "html" for s in srcs))

    def test_custom_db_env_path(self):
        custom = self.tmp / "separate" / "custom_intel.db"
        os.environ["OMNI_INTEL_DB"] = str(custom)
        self.assertEqual(intel.db_path(), custom)
        intel.ensure_schema(seed=False)
        self.assertTrue(custom.exists())

    def test_seed_file_import_on_fresh_db(self):
        os.environ["OMNI_INTEL_AUTO_SEED"] = "1"
        # 新路径首次初始化触发种子导入
        cfg.DATA_DIR = self.tmp / "seeded"
        intel.ensure_schema(seed=True)
        ov = intel.overview()
        self.assertGreaterEqual(ov["stats"]["total"], 200)
        self.assertGreaterEqual(ov["stats"]["companies"], 12)

    def test_parse_rss_and_clean_html(self):
        xml = """<?xml version="1.0"?><rss version="2.0"><channel>
        <item><title>DeepSeek-V9 发布</title><link>https://api-docs.deepseek.com/news/news261229/?utm_source=rss</link>
        <description><![CDATA[<p>新模型支持 <b>长上下文</b> 推理</p><script>alert(1)</script>]]></description>
        <pubDate>Tue, 29 Dec 2026 08:00:00 GMT</pubDate><category>模型</category></item>
        </channel></rss>"""
        recs = intel.parse_rss(xml)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["title"], "DeepSeek-V9 发布")
        self.assertNotIn("script", recs[0]["summary"].lower())
        rep = intel.upsert_items(recs, default_company="deepseek", default_source="测试RSS")
        self.assertEqual(rep["inserted"], 1)
        item = intel.list_items()["items"][0]
        self.assertEqual(item["company_slug"], "deepseek")
        self.assertTrue(item["published_at"].startswith("2026-12-29"))

    def test_markdown_modes(self):
        m1 = intel.parse_markdown_changelog(MOONSHOT_MD, {"mode": "subheading", "canonical_url": "https://platform.moonshot.cn/docs/changelog"})
        self.assertEqual(len(m1), 2)
        self.assertIn("Kimi K3.2 Flash", m1[0]["title"])
        self.assertEqual(m1[0]["url"], "https://platform.moonshot.cn/docs/guide/kimi-k3-2-flash")
        self.assertTrue(m1[0]["published_at"].startswith("2026-12"))

        m2 = intel.parse_markdown_changelog(ZHIPU_MD, {"mode": "bold_title", "canonical_url": "https://docs.bigmodel.cn/cn/update/new-releases"})
        self.assertEqual(len(m2), 2)
        self.assertEqual(m2[0]["title"], "GLM-5.4 模型 API 上线")
        self.assertEqual(m2[0]["url"], "https://docs.bigmodel.cn/cn/guide/models/glm-5.4")
        self.assertNotIn("💬", m2[0]["summary"])
        self.assertIn("1M 上下文", m2[0]["summary"])
        self.assertTrue(m2[1]["published_at"].startswith("2026-11-23"))

        m3 = intel.parse_markdown_changelog(MINIMAX_MD, {"mode": "date_heading", "canonical_url": "https://x"})
        self.assertEqual(m3[0]["title"], "MiniMax M4")
        self.assertEqual(m3[0]["url"], "https://www.minimax.cn/blog/m4")
        self.assertTrue(m3[1]["title"].startswith("海螺视频升级"))

        m4 = intel.parse_markdown_changelog(VOLC_MD, {"mode": "table", "row_filter": ["字节跳动", "doubao"], "canonical_url": "https://ark.volcengine.com/x"})
        self.assertEqual(len(m4), 1)
        self.assertIn("doubao-seedance-2-6-261215", m4[0]["title"])
        self.assertTrue(m4[0]["published_at"].startswith("2026-12-15"))

    def test_sitemap_parser_with_mock_details(self):
        def fake_fetch(url, timeout=20, max_bytes=0):
            return """<html><head>
            <meta property="og:title" content="Claude 全新功能 | Anthropic">
            <meta property="og:description" content="Claude 新增了一项实用能力">
            <meta property="article:published_time" content="2026-12-21T12:00:00Z">
            <meta property="og:image" content="https://cdn.example.com/og.png">
            </head><body><script>bad()</script><article><p>这是详情页的第一段正文，长度足够用于测试正文抓取逻辑是否生效。</p></article></body></html>"""
        orig = intel.fetch_url
        intel.fetch_url = fake_fetch
        try:
            recs = intel.parse_sitemap_items(SITEMAP_XML, {
                "url_regex": r"https://www\.anthropic\.com/news/(?!policy/?$)[a-z0-9-]{10,}/?$",
                "limit": 10, "fetch_details": True,
            })
        finally:
            intel.fetch_url = orig
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["title"], "Claude 全新功能")
        self.assertEqual(recs[0]["published_at"], "2026-12-21T12:00:00Z")
        self.assertNotIn("bad()", recs[0]["content"])

    def test_hf_and_html_list_parsers(self):
        hf = intel.parse_hf_models(json.dumps([
            {"modelId": "org/model-1", "createdAt": "2026-12-16T13:27:53.000Z", "pipeline_tag": "text-generation",
             "likes": 12, "downloads": 1000, "tags": ["license:mit", "arxiv:1234.5678"], "cardData": {"license": "mit"}}
        ]), {"limit": 5})
        self.assertEqual(len(hf), 1)
        self.assertIn("org/model-1", hf[0]["title"])
        self.assertEqual(hf[0]["url"], "https://huggingface.co/org/model-1")
        self.assertNotIn("arxiv:1234.5678", hf[0]["tags"])

        html = '<html><body><a href="/news/123"><h3>混元新模型发布</h3>支持长文本理解 产品快讯 2026.12.20</a>' \
               '<a href="https://mp.weixin.qq.com/s/abc123"><h3>Hy ASR 新模型开源</h3>更好用的语音识别 2026.12.14</a></body></html>'
        hrecs = intel.parse_html_list(html, {"link_filter": ["mp.weixin.qq.com/s/"], "text_include": ["发布", "开源"]},
                                      page_url="https://science.tencent.com/dayanAI4S/news/")
        self.assertEqual(len(hrecs), 1)
        self.assertEqual(hrecs[0]["title"], "Hy ASR 新模型开源")
        self.assertEqual(hrecs[0]["published_at"], "2026-12-14")

    def test_dedupe_url_canonicalization_and_updates(self):
        r1 = intel.upsert_items([
            {"title": "OpenAI 发布 GPT-X", "summary": "简短", "url": "https://openai.com/news/gpt-x/?utm_source=twitter",
             "company_slug": "openai", "published_at": "2026-12-20"}
        ])
        self.assertEqual(r1["inserted"], 1)
        r2 = intel.upsert_items([
            {"title": "OpenAI 发布 GPT-X", "summary": "这是补充后的详细摘要，长度明显大于原先摘要因此应该触发正文摘要补全更新逻辑。",
             "url": "https://openai.com/news/gpt-x", "company_slug": "openai"}
        ])
        self.assertEqual(r2["updated"], 1)
        self.assertEqual(intel.overview()["stats"]["total"], 1)
        r3 = intel.ingest_payload({"records": [{"title": "", "url": "https://x.ai/1"}]})
        self.assertEqual(len(r3["rejected"]), 1)

    def test_fetch_url_gzip_decoding(self):
        payload = json.dumps({"ok": True, "msg": "中文 gzip 测试"}).encode("utf-8")
        gz = gzip.compress(payload)

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                return

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(gz)))
                self.end_headers()
                self.wfile.write(gz)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            u = f"http://127.0.0.1:{srv.server_address[1]}/feed"
            out = intel.fetch_url(u)
            self.assertEqual(json.loads(out)["msg"], "中文 gzip 测试")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_save_and_delete_source(self):
        r = intel.save_source({"name": "测试源", "kind": "rss", "url": "https://example.com/feed", "company_slug": "openai"})
        sid = r["id"]
        intel.save_source({"id": sid, "name": "测试源2", "kind": "rss", "url": "https://example.com/feed2",
                           "company_slug": "openai", "enabled": False})
        found = [s for s in intel.list_sources() if s["id"] == sid][0]
        self.assertEqual(found["name"], "测试源2")
        self.assertFalse(found["enabled"])
        self.assertTrue(intel.delete_source(sid))
        with self.assertRaises(intel.IntelError):
            intel.save_source({"name": "坏", "kind": "bad", "url": "https://example.com"})


class TestIntelWeb(Base):
    def setUp(self):
        super().setUp()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.httpd.server_address[:2]
        self.base = f"http://{host}:{port}"
        self.opener = urllib.request.build_opener(self._NoRedirectHandler())
        web._login_fails.clear()
        intel.upsert_items([
            {"title": "DeepSeek-V5 模型发布", "summary": "全新模型开源发布", "url": "https://api-docs.deepseek.com/news/n1/",
             "company_slug": "deepseek", "category": "model", "published_at": "2026-12-20T10:00:00+08:00"},
            {"title": "OpenAI 官方价格调整公告", "summary": "API 调价通知", "url": "https://openai.com/news/price/",
             "company_slug": "openai", "category": "announcement", "published_at": "2026-12-21T10:00:00+08:00"},
        ])

    @staticmethod
    def _NoRedirectHandler():
        class NR(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None
        return NR

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        web._login_fails.clear()
        super().tearDown()

    def req(self, method, path, body=None, cookie=None, csrf=True, token=None):
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if cookie:
            headers["Cookie"] = cookie
        if token:
            headers["Authorization"] = "Bearer " + token
        if method == "POST" and csrf:
            headers["X-Requested-With"] = "omni"
        r = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(r, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def login(self):
        code, hdrs, _ = self.req("POST", "/api/auth/login", {"username": "alice", "password": "password12"}, csrf=False)
        self.assertEqual(code, 200)
        return hdrs["Set-Cookie"].split(";", 1)[0]

    def test_public_portal_and_hidden_workbench_routes(self):
        code, hdrs, raw = self.req("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("AI Pulse", raw.decode("utf-8"))
        code, hdrs, _ = self.req("GET", "/omni")
        self.assertEqual(code, 302)
        self.assertEqual(hdrs["Location"], "/login?next=/omni")

        cookie = self.login()
        code, _, raw = self.req("GET", "/omni", cookie=cookie)
        self.assertEqual(code, 200)
        self.assertIn(b"/api/", raw)
        code, _, _ = self.req("GET", "/", cookie=cookie)
        self.assertEqual(code, 200)  # 登录后访问 / 仍是公开门户

    def test_public_read_apis_and_admin_guards(self):
        code, _, raw = self.req("GET", "/api/intel/overview")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["stats"]["total"], 2)
        code, _, raw = self.req("GET", "/api/intel/items?company=deepseek&category=model")
        self.assertEqual(code, 200)
        items = json.loads(raw)["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["company_slug"], "deepseek")
        iid = items[0]["id"]
        code, _, raw = self.req("GET", "/api/intel/items/" + iid)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["item"]["id"], iid)
        code, _, _ = self.req("GET", "/api/intel/items/not_exist")
        self.assertEqual(code, 404)

        code, _, _ = self.req("GET", "/api/intel/sources")
        self.assertEqual(code, 401)
        code, _, _ = self.req("POST", "/api/intel/sync", {})
        self.assertEqual(code, 401)
        code, _, _ = self.req("POST", "/api/intel/ingest", {"title": "x"}, csrf=False)
        self.assertEqual(code, 401)

        cookie = self.login()
        code, _, _ = self.req("POST", "/api/intel/items/update", {"id": iid, "is_featured": True}, cookie=cookie, csrf=False)
        self.assertEqual(code, 403)  # CSRF 校验

    def test_token_ingest_and_feed_mirror(self):
        tok = tokens.add_token("pusher", "feed:ingest", self.uid)["token"]
        code, _, raw = self.req("POST", "/api/intel/ingest",
                                {"title": "Qwen 新开源模型发布", "url": "https://qwen.ai/blog/q1", "company": "qwen"},
                                csrf=False, token=tok)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["inserted"], 1)

        # omni.feed.v1 推送到 ai.announcements 自动镜像到情报库
        env = {"schema": "omni.feed.v1", "dataset": "ai.announcements", "source": "node-a",
               "records": [{"title": "Anthropic 官方公告推送", "summary": "来自分发总线", "url": "https://www.anthropic.com/news/p1",
                            "published_at": "2026-12-28T00:00:00Z"}]}
        rep = feed.ingest_envelope(env, user_id=self.uid)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep.get("intel_mirror", {}).get("inserted"), 1)

        # 非目标数据集不镜像
        env2 = dict(env, dataset="other.metrics")
        feed.ingest_envelope(env2, user_id=self.uid)
        res = intel.list_items(q="metrics")
        self.assertEqual(res["total"], 0)

        # 会话登录后也可管理条目
        cookie = self.login()
        code, _, raw = self.req("GET", "/api/intel/sources", cookie=cookie)
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["sources"])
        iid = intel.list_items(q="Qwen 新开源")["items"][0]["id"]
        code, _, _ = self.req("POST", "/api/intel/items/delete", {"id": iid}, cookie=cookie)
        self.assertEqual(code, 200)
