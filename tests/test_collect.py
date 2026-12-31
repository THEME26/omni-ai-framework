"""采集脚手架离线测试：网页抽取、aiohttp 引擎、扩展桥、定时调度与 Web 接口。"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from omni import auth, collect, config as cfg, feed, scrape, store, tokens

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


LIST_HTML = """<html><head><title>News List</title></head><body>
<div id="items">
  <article class="item"><h2><a href="/a/1">第一条新闻</a></h2><p class="summary">摘要一</p></article>
  <article class="item"><h2><a href="/a/2">第二条新闻</a></h2><p class="summary">摘要二</p></article>
  <article class="item"><h2><a class="ad" href="/a/3">广告</a></h2><p class="summary">忽略</p></article>
</div></body></html>"""

JSON_PAYLOAD = {
    "data": {
        "items": [
            {"title": "J1", "link": "https://example.com/j1", "score": 1},
            {"title": "J2", "link": "https://example.com/j2", "score": 2},
        ]
    }
}


class MiniSite:
    """本地测试站点：/list、/json、/playwright（JS 渲染）。"""

    def __init__(self):
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):  # noqa: N802
                path = self.path.split("?", 1)[0]
                if path == "/list":
                    body = LIST_HTML.encode("utf-8")
                    ctype = "text/html; charset=utf-8"
                elif path == "/json":
                    body = json.dumps(JSON_PAYLOAD, ensure_ascii=False).encode("utf-8")
                    ctype = "application/json; charset=utf-8"
                elif path == "/playwright":
                    body = (
                        "<html><head><title>动态页</title></head><body><div id='app'></div>"
                        "<script>document.getElementById('app').innerHTML = "
                        "'<ul><li class=\"row\"><span class=\"t\">动态标题一</span></li>"
                        "<li class=\"row\"><span class=\"t\">动态标题二</span></li></ul>';</script>"
                        "</body></html>"
                    ).encode("utf-8")
                    ctype = "text/html; charset=utf-8"
                elif path == "/slow":
                    time.sleep(0.15)
                    body = LIST_HTML.encode("utf-8")
                    ctype = "text/html; charset=utf-8"
                else:
                    body = b"not found"
                    ctype = "text/plain"
                    self.send_response(404)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


LIST_EXTRACT = {
    "format": "html",
    "list": "div#items article.item",
    "fields": {
        "title": {"selector": "h2 a"},
        "url": {"selector": "h2 a", "attr": "href"},
        "summary": {"selector": "p.summary"},
    },
}


class TestScrape(unittest.TestCase):
    def test_select_and_extract_html(self):
        root = scrape.parse_html(LIST_HTML)
        items = scrape.select(root, "div#items article.item")
        self.assertEqual(len(items), 3)
        self.assertEqual(len(scrape.select(root, "article.item h2 > a")), 3)
        with self.assertRaises(scrape.ScrapeError):  # 伪类不支持 → 报错
            scrape.select(root, "article:first-child")
        recs = scrape.extract_records(LIST_HTML, LIST_EXTRACT, base_url="http://example.com/news/")
        self.assertEqual([r["title"] for r in recs], ["第一条新闻", "第二条新闻", "广告"])
        self.assertEqual(recs[0]["url"], "http://example.com/a/1")
        self.assertEqual(recs[1]["summary"], "摘要二")
        self.assertEqual(scrape.extract_records(LIST_HTML, {**LIST_EXTRACT, "limit": 1})[0]["title"], "第一条新闻")
        # 属性选择器、all、默认值、正则
        recs2 = scrape.extract_records(
            LIST_HTML,
            {
                "format": "html",
                "list": "article.item",
                "fields": {
                    "title": {"selector": "h2 a", "regex": r"第(.)条", "group": 1, "default": "?"},
                    "hrefs": {"selector": "h2 a", "attr": "href", "all": True},
                },
            },
            base_url="http://x.test/",
        )
        self.assertEqual(recs2[0]["title"], "一")
        self.assertEqual(recs2[2]["title"], "?")
        self.assertEqual(recs2[0]["hrefs"], ["http://x.test/a/1"])

        ad = scrape.select(root, "a.ad")
        self.assertEqual(len(ad), 1)
        attr_nodes = scrape.select(root, 'article[class~="item"]')
        self.assertEqual(len(attr_nodes), 3)

    def test_extract_json(self):
        content = json.dumps(JSON_PAYLOAD, ensure_ascii=False)
        recs = scrape.extract_records(
            content,
            {
                "format": "json",
                "list": "data.items",
                "fields": {"title": "title", "url": {"path": "link"}, "score": {"path": "score"}},
            },
        )
        self.assertEqual([r["title"] for r in recs], ["J1", "J2"])
        self.assertEqual(recs[1]["score"], 2)
        self.assertEqual(scrape.json_path(JSON_PAYLOAD, "data.items[0].title"), "J1")
        self.assertIsNone(scrape.json_path(JSON_PAYLOAD, "data.nope"))
        with self.assertRaises(scrape.ScrapeError):
            scrape.extract_records(content, {"format": "json", "fields": {}})

    def test_validate_extract(self):
        with self.assertRaises(scrape.ScrapeError):
            scrape.validate_extract({"format": "xml", "fields": {"a": "b"}})
        with self.assertRaises(scrape.ScrapeError):
            scrape.validate_extract({"format": "html", "fields": {}})
        with self.assertRaises(scrape.ScrapeError):
            scrape.validate_extract({"format": "html", "fields": {"a": {"regex": "("}}})
        out = scrape.validate_extract({"format": "html", "fields": {"a": "p"}, "limit": "5"})
        self.assertEqual(out["limit"], 5)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omni_collect_"))
        self._old = (cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR, cfg.CONFIG_DIR, cfg.WORKSPACE_DIR)
        cfg.DATA_DIR = self.tmp / "data"
        cfg.DB_PATH = cfg.DATA_DIR / "omni.db"
        cfg.BLOB_DIR = cfg.DATA_DIR / "blobs"
        cfg.WORKSPACE_DIR = cfg.DATA_DIR / "workspace"
        cfg.CONFIG_DIR = self.tmp / "config"
        cfg.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        store.init_db()
        self.uid = auth.create_user("alice", "password12")["id"]
        self.uid2 = auth.create_user("bob", "password12")["id"]
        self.site = MiniSite()

    def tearDown(self):
        self.site.close()
        shutil.rmtree(self.tmp, ignore_errors=True)
        cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR, cfg.CONFIG_DIR, cfg.WORKSPACE_DIR = self._old

    def save_list_collector(self, name="news", engine="aiohttp", **extra):
        spec = {"url": self.site.base + "/list", "dataset": "news.test", "extract": LIST_EXTRACT}
        spec.update(extra)
        return collect.save_collector(self.uid, name, engine, spec)


class TestCollectAiohttp(Base):
    def test_run_extract_ingest_dedupe(self):
        col = self.save_list_collector()
        self.assertEqual(col["spec"]["dataset"], "news.test")
        self.assertEqual(col["version"], 1)
        run = collect.run_collector(col["id"], owner_id=self.uid)
        self.assertEqual(run["status"], "done", run)
        self.assertEqual(run["fetched"], 1)
        self.assertEqual(run["records"], 3)
        self.assertEqual(run["accepted"], 3)
        self.assertEqual(run["duplicates"], 0)
        recs = feed.list_records(dataset="news.test")
        self.assertEqual(len(recs), 3)
        titles = {r["record"]["title"] for r in recs}
        self.assertEqual(titles, {"第一条新闻", "第二条新闻", "广告"})
        first = [r for r in recs if r["record"]["title"] == "第一条新闻"][0]
        self.assertEqual(first["record"]["url"], self.site.base + "/a/1")
        self.assertEqual(first["source"], col["id"])
        # 再跑一次：同 key 去重
        run2 = collect.run_collector(col["name"], owner_id=self.uid)
        self.assertEqual(run2["status"], "done")
        self.assertEqual(run2["accepted"], 0)
        self.assertEqual(run2["duplicates"], 3)
        self.assertEqual(len(feed.list_records(dataset="news.test")), 3)
        # 同一名称重复保存 → 版本 +1
        col2 = self.save_list_collector()
        self.assertEqual(col2["version"], 2)
        self.assertEqual(len(collect.list_collectors(self.uid)), 1)

    def test_json_and_multiple_urls_partial(self):
        col = collect.save_collector(
            self.uid,
            "json_site",
            "aiohttp",
            {
                "dataset": "json.test",
                "urls": [self.site.base + "/json", "http://127.0.0.1:1/nope"],
                "extract": {
                    "format": "json",
                    "list": "data.items",
                    "fields": {"title": "title", "url": "link"},
                },
            },
        )
        run = collect.run_collector(col["id"], owner_id=self.uid)
        self.assertEqual(run["status"], "partial", run)
        self.assertEqual(run["fetched"], 1)
        self.assertEqual(run["records"], 2)
        self.assertEqual(run["accepted"], 2)
        self.assertIn("nope", run["error"])
        self.assertEqual(sorted(r["record"]["title"] for r in feed.list_records("json.test")), ["J1", "J2"])

    def test_concurrent_urls_and_request_options(self):
        col = collect.save_collector(
            self.uid,
            "multi",
            "aiohttp",
            {
                "dataset": "multi.test",
                "urls": [self.site.base + "/slow", self.site.base + "/list", self.site.base + "/list"],
                "request": {"concurrency": 2, "timeout": 10, "headers": {"X-Test": "1"}},
                "extract": LIST_EXTRACT,
            },
        )
        run = collect.run_collector(col["id"], owner_id=self.uid)
        self.assertEqual(run["status"], "done", run)
        # urls 里重复的 /list 在保存时已去重，只剩 2 个 URL
        self.assertEqual(len(col["spec"]["urls"]), 2)
        self.assertEqual(run["fetched"], 2)
        # 两页内容相同、记录 url 相同 → 第一页入 3 条，第二页 3 条全部按重复跳过
        self.assertEqual(run["accepted"], 3)
        self.assertEqual(run["duplicates"], 3)

    def test_validation_and_disabled(self):
        with self.assertRaises(collect.CollectError):
            collect.save_collector(self.uid, "bad1", "curl", {"url": self.site.base + "/list", "extract": LIST_EXTRACT})
        with self.assertRaises(collect.CollectError):
            collect.save_collector(self.uid, "bad2", "aiohttp", {"url": "ftp://x", "extract": LIST_EXTRACT})
        with self.assertRaises(collect.CollectError):
            collect.save_collector(self.uid, "bad3", "aiohttp", {"url": self.site.base + "/list", "extract": {}})
        with self.assertRaises(collect.CollectError):
            collect.save_collector(self.uid, "bad4", "aiohttp", {"url": self.site.base + "/list", "extract": LIST_EXTRACT,
                                                                 "browser": {"actions": [{"op": "eval"}]}})
        col = self.save_list_collector(name="off_col")
        collect.set_collector_enabled(col["id"], self.uid, False)
        with self.assertRaises(collect.CollectError):
            collect.run_collector(col["id"], owner_id=self.uid)
        # 归属隔离
        self.assertIsNone(collect.get_collector(col["id"], owner_id=self.uid2))
        with self.assertRaises(collect.CollectError):
            collect.run_collector(col["id"], owner_id=self.uid2)

    def test_playwright_engine_optional(self):
        """已安装 playwright 与可用浏览器时才跑真实渲染；否则只验证缺依赖时的报错路径。"""
        col = self.save_list_collector(name="pw", engine="playwright", url=self.site.base + "/playwright",
                                       extract={"format": "html", "list": "li.row", "fields": {"title": "span.t"}})
        exe = os.environ.get("OMNI_TEST_BROWSER", "")
        if exe:
            col = collect.save_collector(self.uid, "pw", "playwright",
                                         {"url": self.site.base + "/playwright", "dataset": "pw.test",
                                          "extract": {"format": "html", "list": "li.row", "fields": {"title": "span.t"}},
                                          "browser": {"executable_path": exe, "timeout_ms": 15000}})
        try:
            run = collect.run_collector(col["id"], owner_id=self.uid)
        except collect.EngineUnavailable as e:  # 理论上 run_collector 会吞掉并记为 failed
            self.fail(f"不应抛异常: {e}")
        if run["status"] == "failed" and "playwright" in run["error"].lower():
            self.skipTest("环境未安装 playwright / 浏览器：" + run["error"][:120])
        self.assertEqual(run["status"], "done", run)
        titles = sorted(r["record"]["title"] for r in feed.list_records("pw.test"))
        self.assertEqual(titles, ["动态标题一", "动态标题二"])


class TestExtensionBridge(Base):
    def _ext_collector(self):
        return collect.save_collector(
            self.uid,
            "ext_news",
            "extension",
            {"url": self.site.base + "/list", "dataset": "ext.test", "extract": LIST_EXTRACT},
        )

    def test_bridge_collect_flow(self):
        col = self._ext_collector()
        run = collect.run_collector(col["id"], owner_id=self.uid)
        self.assertEqual(run["status"], "waiting_browser")
        self.assertTrue(run["bridge_task_id"])
        task = collect.next_bridge_task(self.uid, wait_seconds=0)
        self.assertIsNotNone(task)
        self.assertEqual(task["kind"], "collect")
        self.assertEqual(task["payload"]["urls"], [self.site.base + "/list"])
        self.assertEqual(task["status"], "leased")
        # 同一时刻已被租走 → 没有第二个
        self.assertIsNone(collect.next_bridge_task(self.uid, wait_seconds=0))
        # 伪造扩展回传页面 HTML
        done = collect.complete_bridge_task(
            task["id"], True, {"pages": [{"url": self.site.base + "/list", "html": LIST_HTML, "title": "News"}]}
        )
        self.assertEqual(done["status"], "done")
        run2 = collect.get_run(run["id"])
        self.assertEqual(run2["status"], "done", run2)
        self.assertEqual(run2["records"], 3)
        self.assertEqual(run2["accepted"], 3)
        self.assertEqual(len(feed.list_records("ext.test")), 3)

    def test_bridge_wait_and_failure(self):
        col = self._ext_collector()
        # 先入队再 --wait：在另一个线程冒充扩展领取并回传
        def fake_ext():
            deadline = time.time() + 5
            while time.time() < deadline:
                t = collect.next_bridge_task(self.uid, wait_seconds=1)
                if t:
                    collect.complete_bridge_task(t["id"], True, {"html": LIST_HTML, "url": self.site.base + "/list"})
                    return
                time.sleep(0.1)

        th = threading.Thread(target=fake_ext, daemon=True)
        th.start()
        run = collect.run_collector(col["id"], owner_id=self.uid, wait=True, timeout=8)
        th.join(timeout=2)
        self.assertEqual(run["status"], "done", run)

        # 扩展报错 → 任务失败、运行失败
        run2 = collect.run_collector(col["id"], owner_id=self.uid)
        task = collect.next_bridge_task(self.uid, wait_seconds=0)
        collect.complete_bridge_task(task["id"], False, error="页面打开超时")
        run2b = collect.get_run(run2["id"])
        self.assertEqual(run2b["status"], "failed")
        self.assertIn("页面打开超时", run2b["error"])
        self.assertEqual(collect.get_bridge_task(task["id"])["status"], "failed")

    def test_lease_expiry_and_ops(self):
        task_id = collect.enqueue_bridge_task(self.uid, kind="ops", payload={"steps": [{"op": "open", "url": self.site.base + "/list"}]})
        t = collect.next_bridge_task(self.uid, wait_seconds=0)
        self.assertEqual(t["id"], task_id)
        with store._db() as conn:
            conn.execute("UPDATE collect_bridge_tasks SET lease_until=? WHERE id=?", (time.time() - 5, task_id))
        t2 = collect.next_bridge_task(self.uid, wait_seconds=0)
        self.assertEqual(t2["id"], task_id, "租约过期应重新可领取")
        done = collect.complete_bridge_task(task_id, True, {"url": self.site.base + "/list", "results": [{"op": "open"}]})
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["result"]["results"][0]["op"], "open")

    def test_browser_ops_api(self):
        task = collect.run_browser_ops(self.uid, [{"op": "open", "url": self.site.base + "/list"},
                                                  {"op": "wait", "selector": "article.item"},
                                                  {"op": "extract", "selector": "article.item h2 a"}])
        self.assertEqual(task["kind"], "ops")
        self.assertEqual(task["status"], "pending")
        t = collect.next_bridge_task(self.uid, wait_seconds=0)
        self.assertEqual(t["payload"]["steps"][1], {"op": "wait", "selector": "article.item"})
        collect.complete_bridge_task(t["id"], True, {"results": [{"op": "extract", "value": "第一条新闻"}]})
        got = collect.get_bridge_task(task["id"])
        self.assertEqual(got["status"], "done")
        with self.assertRaises(collect.CollectError):
            collect.run_browser_ops(self.uid, [{"op": "eval", "code": "1"}])
        with self.assertRaises(collect.CollectError):
            collect.run_browser_ops(self.uid, [])


class TestSchedule(Base):
    def test_parse_every_and_cron(self):
        self.assertEqual(collect.parse_every(600), 600)
        self.assertEqual(collect.parse_every("10m"), 600)
        self.assertEqual(collect.parse_every("2h"), 7200)
        self.assertEqual(collect.parse_every("1d"), 86400)
        for bad in ("abc", "0s", "", True, -5):
            with self.assertRaises(collect.CollectError):
                collect.parse_every(bad)

        base = time.mktime((2026, 12, 31, 10, 7, 30, 0, 0, -1))
        # 每小时整点：下一次 11:00
        nxt = collect.next_cron_time("0 * * * *", base)
        self.assertEqual(time.localtime(nxt)[:5], (2026, 12, 31, 11, 0))
        # 每 15 分钟：下一次 10:15
        nxt = collect.next_cron_time("*/15 * * * *", base)
        self.assertEqual(time.localtime(nxt)[:5], (2026, 12, 31, 10, 15))
        # 工作日 08:30：2026-12-31 是周四 → 明天 2027-01-01 周五 08:30（若跨年）
        nxt = collect.next_cron_time("30 8 * * 1-5", base)
        self.assertEqual(time.localtime(nxt)[:5], (2027, 1, 1, 8, 30))
        # 每月 1 号 0 点 → 2027-01-01 00:00
        nxt = collect.next_cron_time("0 0 1 * *", base)
        self.assertEqual(time.localtime(nxt)[:5], (2027, 1, 1, 0, 0))
        for bad in ("* * * *", "60 * * * *", "* 25 * * *", "a b c d e", "*/0 * * * *"):
            with self.assertRaises(collect.CollectError):
                collect.normalize_trigger({"cron": bad})
        self.assertEqual(collect.normalize_trigger("every:30s"), {"every": 30})
        self.assertEqual(collect.normalize_trigger("0 3 * * *"), {"cron": "0 3 * * *"})

    def test_schedule_tick_lifecycle(self):
        col = self.save_list_collector(name="sched_news")
        sch = collect.save_schedule(self.uid, col["id"], {"every": 60}, name="每分")
        self.assertTrue(sch["enabled"])
        self.assertGreater(sch["next_run_at"], time.time() + 50)
        # 未到期 tick 不执行
        self.assertEqual(collect.tick(owner_id=self.uid, now=time.time()), [])
        # 到期 tick 触发一次采集
        due = sch["next_run_at"] + 1
        out = collect.tick(owner_id=self.uid, now=due)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["status"], "done", out)
        sch2 = collect.get_schedule(sch["id"])
        self.assertEqual(sch2["last_status"], "done")
        self.assertEqual(sch2["last_run_id"], out[0]["run_id"])
        self.assertGreater(sch2["next_run_at"], due)
        # 同一时刻再次 tick 不重复执行
        self.assertEqual(collect.tick(owner_id=self.uid, now=due), [])
        # 其他用户看不到
        self.assertEqual(collect.list_schedules(self.uid2), [])
        self.assertIsNone(collect.get_schedule(sch["id"], owner_id=self.uid2))
        # 暂停 / 恢复 / 删除
        paused = collect.set_schedule_enabled(sch["id"], self.uid, False)
        self.assertFalse(paused["enabled"])
        self.assertIsNone(paused["next_run_at"])
        self.assertEqual(collect.tick(owner_id=self.uid, now=time.time() + 999999), [])
        resumed = collect.set_schedule_enabled(sch["id"], self.uid, True)
        self.assertIsNotNone(resumed["next_run_at"])
        self.assertTrue(collect.delete_schedule(sch["id"], self.uid))
        self.assertIsNone(collect.get_schedule(sch["id"]))
        # 删除采集器级联删除计划
        sch3 = collect.save_schedule(self.uid, col["id"], {"cron": "0 3 * * *"})
        collect.delete_collector(col["id"], self.uid)
        self.assertIsNone(collect.get_schedule(sch3["id"]))

    def test_scheduler_env_switch(self):
        old = os.environ.get("OMNI_SCHEDULER")
        try:
            os.environ.pop("OMNI_SCHEDULER", None)
            self.assertTrue(collect.scheduler_enabled())
            os.environ["OMNI_SCHEDULER"] = "off"
            self.assertFalse(collect.scheduler_enabled())
        finally:
            if old is None:
                os.environ.pop("OMNI_SCHEDULER", None)
            else:
                os.environ["OMNI_SCHEDULER"] = old


class TestCollectWeb(Base):
    def setUp(self):
        super().setUp()
        from omni import web

        self.web = web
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

    def req(self, method, path, body=None, cookie=None, csrf=True, headers=None):
        hdrs = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        if cookie:
            hdrs["Cookie"] = cookie
        if method == "POST" and csrf and cookie:
            hdrs["X-Requested-With"] = "omni"
        r = urllib.request.Request(self.base + path, data=data, headers=hdrs, method=method)
        try:
            with self.opener.open(r, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    @staticmethod
    def j(raw: bytes) -> dict:
        return json.loads(raw.decode("utf-8"))

    def login(self) -> str:
        code, hdrs, raw = self.req("POST", "/api/auth/login", {"username": "alice", "password": "password12"},
                                   csrf=False)
        self.assertEqual(code, 200, raw)
        return hdrs["Set-Cookie"].split(";", 1)[0]

    def test_collect_web_flow(self):
        cookie = self.login()
        # 未登录 401
        code, _, _ = self.req("GET", "/api/collect/collectors")
        self.assertEqual(code, 401)
        # 新建采集器
        code, _, raw = self.req("POST", "/api/collect/collectors", {
            "name": "web_news", "engine": "aiohttp",
            "spec": {"url": self.site.base + "/list", "dataset": "web.test", "extract": LIST_EXTRACT},
        }, cookie=cookie)
        self.assertEqual(code, 200, raw)
        col = self.j(raw)["collector"]
        self.assertEqual(col["spec"]["dataset"], "web.test")
        # 列表 / 详情
        code, _, raw = self.req("GET", "/api/collect/collectors", cookie=cookie)
        self.assertEqual([c["id"] for c in self.j(raw)["collectors"]], [col["id"]])
        code, _, raw = self.req("GET", f"/api/collect/collectors/{col['id']}", cookie=cookie)
        self.assertEqual(code, 200)
        # 立即运行（wait=true 同步返回）
        code, _, raw = self.req("POST", f"/api/collect/collectors/{col['id']}/run", {"wait": True}, cookie=cookie)
        self.assertEqual(code, 200, raw)
        run = self.j(raw)["run"]
        self.assertEqual(run["status"], "done", run)
        code, _, raw = self.req("GET", f"/api/collect/runs/{run['id']}", cookie=cookie)
        self.assertEqual(self.j(raw)["run"]["accepted"], 3)
        # 计划：创建 / 列表 / tick / 暂停 / 删除
        code, _, raw = self.req("POST", "/api/collect/schedules", {"collector_id": col["id"], "every": "1h"}, cookie=cookie)
        self.assertEqual(code, 200, raw)
        sch = self.j(raw)["schedule"]
        self.assertEqual(sch["trigger"], {"every": 3600})
        code, _, raw = self.req("GET", "/api/collect/schedules", cookie=cookie)
        self.assertEqual(len(self.j(raw)["schedules"]), 1)
        code, _, raw = self.req("POST", "/api/collect/tick", {}, cookie=cookie)
        self.assertEqual(code, 200)
        self.assertEqual(self.j(raw)["runs"], [])
        code, _, raw = self.req("POST", f"/api/collect/schedules/{sch['id']}/pause", {}, cookie=cookie)
        self.assertFalse(self.j(raw)["schedule"]["enabled"])
        code, _, raw = self.req("POST", f"/api/collect/schedules/{sch['id']}/delete", {}, cookie=cookie)
        self.assertTrue(self.j(raw)["deleted"])

    def test_extension_bridge_web(self):
        cookie = self.login()
        # 建 extension 采集器 + 异步运行
        code, _, raw = self.req("POST", "/api/collect/collectors", {
            "name": "ext_web", "engine": "extension",
            "spec": {"url": self.site.base + "/list", "dataset": "extweb.test", "extract": LIST_EXTRACT},
        }, cookie=cookie)
        self.assertEqual(code, 200, raw)
        col = self.j(raw)["collector"]
        code, _, raw = self.req("POST", f"/api/collect/collectors/{col['id']}/run", {}, cookie=cookie)
        self.assertEqual(code, 202, raw)
        # 等后台线程建好运行记录
        run = None
        deadline = time.time() + 5
        while time.time() < deadline:
            code, _, raw = self.req("GET", "/api/collect/runs", cookie=cookie)
            runs = self.j(raw)["runs"]
            if runs:
                run = runs[0]
                if run.get("status") == "waiting_browser":
                    break
            time.sleep(0.05)
        self.assertIsNotNone(run)
        self.assertEqual(run["status"], "waiting_browser")
        # 没令牌不能领任务
        code, _, _ = self.req("POST", "/api/collect/bridge/next?wait=0", csrf=False)
        self.assertEqual(code, 401)
        # 用会话建 bridge 令牌
        code, _, raw = self.req("POST", "/api/tokens", {"name": "ext1", "scopes": "bridge"}, cookie=cookie)
        self.assertEqual(code, 200, raw)
        tok = self.j(raw)["token"]["token"]
        bh = {"X-Omni-Bridge-Token": tok}
        # 预检 CORS
        code, hdrs, _ = self.req("OPTIONS", "/api/collect/bridge/next", csrf=False, headers=bh)
        self.assertEqual(code, 204)
        self.assertEqual(hdrs.get("Access-Control-Allow-Origin"), "*")
        # 扩展轮询领任务
        code, _, raw = self.req("POST", "/api/collect/bridge/next?wait=0", csrf=False, headers=bh)
        self.assertEqual(code, 200, raw)
        task = self.j(raw)["task"]
        self.assertIsNotNone(task)
        self.assertEqual(task["kind"], "collect")
        # 回传
        code, _, raw = self.req("POST", "/api/collect/bridge/result", {
            "task_id": task["id"], "ok": True, "result": {"pages": [{"url": self.site.base + "/list", "html": LIST_HTML}]},
        }, csrf=False, headers=bh)
        self.assertEqual(code, 200, raw)
        self.assertEqual(self.j(raw)["task"]["status"], "done")
        code, _, raw = self.req("GET", f"/api/collect/runs/{run['id']}", cookie=cookie)
        r2 = self.j(raw)["run"]
        self.assertEqual(r2["status"], "done", r2)
        self.assertEqual(r2["accepted"], 3)
        # 状态接口
        code, _, raw = self.req("GET", "/api/collect/bridge/status", csrf=False, headers=bh)
        self.assertEqual(code, 200)
        self.assertTrue(self.j(raw)["ok"])
        # 冒用他人令牌不行：bob 的会话看不到 alice 的运行/任务
        # 用 alice 会话查 bridge tasks
        code, _, raw = self.req("GET", "/api/collect/bridge/tasks", cookie=cookie)
        self.assertEqual(len(self.j(raw)["tasks"]), 1)
        # ops 接口（不等待，返回 pending task）
        code, _, raw = self.req("POST", "/api/collect/browser/ops", {"steps": [{"op": "open", "url": self.site.base + "/list"}]}, cookie=cookie)
        self.assertEqual(code, 200, raw)
        self.assertEqual(self.j(raw)["task"]["kind"], "ops")

    def test_feed_and_token_web(self):
        cookie = self.login()
        # 建 feed:ingest + feed:pull 令牌
        code, _, raw = self.req("POST", "/api/tokens", {"name": "nodeA", "scopes": "feed:ingest,feed:pull"}, cookie=cookie)
        self.assertEqual(code, 200, raw)
        tok = self.j(raw)["token"]["token"]
        H = {"Authorization": f"Bearer {tok}"}
        env = {
            "schema": "omni.feed.v1", "dataset": "cluster.test", "source": "node-a",
            "records": [{"key": "k1", "title": "T1", "url": "https://e.com/1"},
                        {"title": "T2", "url": "https://e.com/2"}],
        }
        # 无令牌、无会话 → 401
        code, _, _ = self.req("POST", "/api/feed/ingest", env, csrf=False)
        self.assertEqual(code, 401)
        # 令牌推送（无需 CSRF/Cookie）
        code, _, raw = self.req("POST", "/api/feed/ingest", env, csrf=False, headers=H)
        self.assertEqual(code, 200, raw)
        rep = self.j(raw)
        self.assertEqual(rep["accepted"], 2)
        self.assertEqual(rep["duplicates"], 0)
        # 再推一次 → 重复
        code, _, raw = self.req("POST", "/api/feed/ingest", env, csrf=False, headers=H)
        self.assertEqual(self.j(raw)["duplicates"], 2)
        # 令牌拉取
        code, _, raw = self.req("GET", "/api/feed/pull?dataset=cluster.test&cursor=0&limit=10", csrf=False, headers=H)
        self.assertEqual(code, 200, raw)
        pulled = self.j(raw)
        self.assertEqual(pulled["count"], 2)
        self.assertEqual(pulled["schema"], "omni.feed.v1")
        self.assertTrue(pulled["cursor"] > 0)
        # 按游标继续拉 → 空
        code, _, raw = self.req("GET", f"/api/feed/pull?dataset=cluster.test&cursor={pulled['cursor']}", csrf=False, headers=H)
        self.assertEqual(self.j(raw)["count"], 0)
        # 只有 bridge 权限的令牌不能推数据 → 403
        code, _, raw = self.req("POST", "/api/tokens", {"name": "extOnly", "scopes": "bridge"}, cookie=cookie)
        tok2 = self.j(raw)["token"]["token"]
        code, _, _ = self.req("POST", "/api/feed/ingest", env, csrf=False,
                              headers={"Authorization": f"Bearer {tok2}"})
        self.assertEqual(code, 403)
        # 吊销后 401
        code, _, raw = self.req("POST", "/api/tokens/revoke", {"name": "nodeA"}, cookie=cookie)
        self.assertEqual(code, 200, raw)
        code, _, _ = self.req("GET", "/api/feed/pull", csrf=False, headers=H)
        self.assertEqual(code, 401)
        # 会话 + CSRF 也能推
        code, _, raw = self.req("POST", "/api/feed/ingest", {
            "dataset": "cluster.test", "records": [{"title": "T3", "url": "https://e.com/3"}],
        }, cookie=cookie)
        self.assertEqual(code, 200, raw)
        self.assertEqual(self.j(raw)["accepted"], 1)
        # 数据集列表 / 记录 / 订阅接口
        code, _, raw = self.req("GET", "/api/feed/datasets", cookie=cookie)
        self.assertEqual(self.j(raw)["datasets"][0]["dataset"], "cluster.test")
        self.assertEqual(self.j(raw)["datasets"][0]["count"], 3)
        code, _, raw = self.req("POST", "/api/feed/subscriptions", {
            "name": "sink", "target_url": "http://127.0.0.1:1/hook", "dataset": "cluster.test",
        }, cookie=cookie)
        self.assertEqual(code, 200, raw)
        sub = self.j(raw)["subscription"]
        self.assertFalse(sub["has_token"])
        code, _, raw = self.req("GET", "/api/feed/subscriptions", cookie=cookie)
        self.assertEqual(len(self.j(raw)["subscriptions"]), 1)
        code, _, raw = self.req("GET", "/api/feed/deliveries", cookie=cookie)
        self.assertEqual(code, 200)
        # 坏的 JSON（用会话 + CSRF 提交）
        r = urllib.request.Request(self.base + "/api/feed/ingest", data=b"{bad", method="POST",
                                   headers={"Cookie": cookie, "X-Requested-With": "omni",
                                            "Content-Type": "application/json"})
        try:
            self.opener.open(r, timeout=5)
            self.fail("应返回 400")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 400)


if __name__ == "__main__":
    unittest.main()
