"""数据分发（omni.feed.v1）离线测试：信封校验、入库去重、游标拉取、订阅投递重试与服务令牌。"""
from __future__ import annotations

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

from omni import auth, config as cfg, feed, store, tokens


class Receiver:
    """本地 webhook 接收端：记录收到的请求，可模拟前 N 次 500。"""

    def __init__(self, fail_times: int = 0):
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                outer.requests.append(
                    {"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": raw}
                )
                if outer.fail_times > 0:
                    outer.fail_times -= 1
                    body = b'{"error":"boom"}'
                    self.send_response(500)
                else:
                    body = b'{"ok":true}'
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.requests: list[dict] = []
        self.fail_times = fail_times
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/hook"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omni_feed_"))
        self._old = (cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR, cfg.CONFIG_DIR, cfg.WORKSPACE_DIR)
        cfg.DATA_DIR = self.tmp / "data"
        cfg.DB_PATH = cfg.DATA_DIR / "omni.db"
        cfg.BLOB_DIR = cfg.DATA_DIR / "blobs"
        cfg.WORKSPACE_DIR = cfg.DATA_DIR / "workspace"
        cfg.CONFIG_DIR = self.tmp / "config"
        cfg.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        store.init_db()
        self.uid = auth.create_user("alice", "password12")["id"]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR, cfg.CONFIG_DIR, cfg.WORKSPACE_DIR = self._old


class TestFeedCore(Base):
    def test_normalize_errors(self):
        for bad in (
            "not a dict",
            {"dataset": "a"},
            {"dataset": "bad name!", "records": [{"title": "x"}]},
            {"dataset": "a", "records": []},
            {"schema": "omni.feed.v2", "dataset": "a", "records": [{"title": "x"}]},
        ):
            with self.assertRaises(feed.FeedError):
                feed.normalize_envelope(bad)
        env = feed.normalize_envelope({"dataset": "a", "records": [{"title": "x"}]})
        self.assertEqual(env["schema"], feed.FEED_SCHEMA)
        self.assertTrue(env["batch_id"].startswith("b_"))
        self.assertEqual(env["schema"], "omni.feed.v1")

    def test_ingest_dedupe_reject_and_pull(self):
        env = {
            "schema": "omni.feed.v1",
            "dataset": "news.a",
            "source": "node-a",
            "batch_id": "batch-1",
            "records": [
                {"key": "k1", "title": "T1", "url": "https://e.com/1", "tags": "a,b", "raw": {"n": 1}},
                {"title": "T2", "url": "https://e.com/2"},                 # key 缺省取 url
                {"title": ["bad"], "url": "https://e.com/bad"},           # 拒绝
                {"key": "k1", "title": "T1-dup"},                         # 批内重复
            ],
        }
        rep = feed.ingest_envelope(env, user_id=self.uid, dispatch=False)
        self.assertEqual(rep["received"], 4)
        self.assertEqual(rep["accepted"], 2)
        self.assertEqual(rep["duplicates"], 1)
        self.assertEqual(len(rep["rejected"]), 1)
        self.assertEqual(rep["rejected"][0]["index"], 2)
        self.assertEqual(rep["batch_id"], "batch-1")
        recs = feed.list_records("news.a")
        self.assertEqual(len(recs), 2)
        by_key = {r["record"]["key"]: r["record"] for r in recs}
        self.assertEqual(by_key["k1"]["tags"], ["a", "b"])
        self.assertEqual(by_key["https://e.com/2"]["title"], "T2")
        # 同批再推：全部重复；batch_id 冲突自动换新
        rep2 = feed.ingest_envelope(env, user_id=self.uid, dispatch=False)
        self.assertEqual(rep2["accepted"], 0)
        self.assertEqual(rep2["duplicates"], 3)  # k1、url2、批内第二个 k1 都命中已有记录
        self.assertEqual(len(rep2["rejected"]), 1)
        self.assertNotEqual(rep2["batch_id"], "batch-1")
        # 数据集与批次
        ds = feed.list_datasets()
        self.assertEqual(ds[0]["dataset"], "news.a")
        self.assertEqual(ds[0]["count"], 2)
        self.assertEqual(len(feed.list_batches("news.a")), 2)
        # 游标分页 pull
        more = [{"title": f"N{i}", "url": f"https://e.com/n{i}"} for i in range(5)]
        feed.ingest_envelope({"dataset": "news.b", "records": more}, dispatch=False)
        page1 = feed.pull_records(dataset="news.b", cursor=0, limit=2)
        self.assertEqual(page1["count"], 2)
        self.assertTrue(page1["has_more"])
        self.assertEqual(page1["cursor"], page1["records"][-1]["seq"])
        page2 = feed.pull_records(dataset="news.b", cursor=page1["cursor"], limit=2)
        page3 = feed.pull_records(dataset="news.b", cursor=page2["cursor"], limit=2)
        self.assertEqual(page3["count"], 1)
        self.assertFalse(page3["has_more"])
        keys = [r["title"] for r in page1["records"] + page2["records"] + page3["records"]]
        self.assertEqual(keys, ["N0", "N1", "N2", "N3", "N4"])
        # 全量流（不指定 dataset）
        allp = feed.pull_records(cursor=0, limit=100)
        self.assertEqual(allp["count"], 7)
        self.assertEqual(allp["dataset"], "*")
        with self.assertRaises(feed.FeedError):
            feed.pull_records(dataset="bad name!", cursor=0)
        with self.assertRaises(feed.FeedError):
            feed.normalize_record({"title": {"x": 1}})
        with self.assertRaises(feed.FeedError):
            feed.normalize_record({"raw": "not-dict"})


class TestFeedDelivery(Base):
    def test_subscription_delivery_and_auth_header(self):
        rx = Receiver()
        try:
            sub = feed.add_subscription(self.uid, "sink1", rx.url, dataset="ds.a", token="receiver-secret")
            self.assertTrue(sub["has_token"])
            self.assertTrue(sub["enabled"])
            # 其他数据集不投递
            r0 = feed.ingest_envelope({"dataset": "ds.other", "records": [{"title": "x", "url": "u0"}]}, sync=True)
            self.assertEqual(r0["deliveries"], 0)
            self.assertEqual(len(rx.requests), 0)
            # 命中订阅：同步投递
            r1 = feed.ingest_envelope(
                {"dataset": "ds.a", "source": "node-a", "batch_id": "b1",
                 "records": [{"key": "k1", "title": "T1", "url": "https://e.com/1"},
                             {"key": "k2", "title": "T2", "url": "https://e.com/2"}]},
                sync=True,
            )
            self.assertEqual(r1["deliveries"], 1)
            self.assertEqual(len(rx.requests), 1)
            got = rx.requests[0]
            self.assertEqual(got["headers"].get("authorization"), "Bearer receiver-secret")
            self.assertEqual(got["headers"].get("x-omni-feed-schema"), "omni.feed.v1")
            env = json.loads(got["body"].decode("utf-8"))
            self.assertEqual(env["schema"], "omni.feed.v1")
            self.assertEqual(env["dataset"], "ds.a")
            self.assertEqual(env["batch_id"], "b1")
            self.assertEqual([r["key"] for r in env["records"]], ["k1", "k2"])
            dl = feed.list_deliveries(self.uid)
            self.assertEqual(len(dl), 1)
            self.assertEqual(dl[0]["status"], "done")
            self.assertEqual(dl[0]["attempts"], 1)
            self.assertEqual(dl[0]["last_status"], 200)
            # 停用订阅后不再创建投递；删除订阅
            feed.set_subscription_enabled(sub["id"], self.uid, False)
            r2 = feed.ingest_envelope({"dataset": "ds.a", "records": [{"title": "T3", "url": "u3"}]}, sync=True)
            self.assertEqual(r2["deliveries"], 0)
            feed.set_subscription_enabled(sub["id"], self.uid, True)
            self.assertTrue(feed.delete_subscription(sub["id"], self.uid))
            self.assertEqual(feed.list_subscriptions(self.uid), [])
            self.assertFalse(feed.delete_subscription(sub["id"], self.uid))
        finally:
            rx.close()

    def test_retry_backoff_and_failure_cap(self):
        rx = Receiver(fail_times=2)
        try:
            feed.add_subscription(self.uid, "flaky", rx.url, dataset="ds.retry")
            rep = feed.ingest_envelope({"dataset": "ds.retry", "records": [{"title": "T", "url": "u"}]}, sync=True)
            self.assertEqual(rep["deliveries"], 1)
            dl = feed.list_deliveries(self.uid)[0]
            self.assertEqual(dl["status"], "pending")
            self.assertEqual(dl["attempts"], 1)
            self.assertEqual(dl["last_status"], 500)
            # 下一次投递时间在退避窗口内 → 立即 deliver 不会再尝试
            self.assertEqual(feed.deliver_pending()["attempted"], 0)
            # 拨回到期后再试两次：第二次成功
            for _ in range(2):
                with store._db() as conn:
                    conn.execute("UPDATE feed_deliveries SET next_attempt_at=0 WHERE status='pending'")
                res = feed.deliver_pending()
                self.assertEqual(res["attempted"], 1)
            dl = feed.list_deliveries(self.uid)[0]
            self.assertEqual(dl["status"], "done", dl)
            self.assertEqual(dl["attempts"], 3)
        finally:
            rx.close()

        rx2 = Receiver(fail_times=99)
        try:
            feed.add_subscription(self.uid, "always_down", rx2.url, dataset="ds.dead")
            feed.ingest_envelope({"dataset": "ds.dead", "records": [{"title": "T", "url": "u"}]}, sync=True)
            for _ in range(feed.MAX_ATTEMPTS):
                with store._db() as conn:
                    conn.execute("UPDATE feed_deliveries SET next_attempt_at=0 WHERE status='pending'")
                feed.deliver_pending()
            dl = [d for d in feed.list_deliveries(self.uid) if d["subscription_name"] == "always_down"][0]
            self.assertEqual(dl["status"], "failed")
            self.assertEqual(dl["attempts"], feed.MAX_ATTEMPTS)
        finally:
            rx2.close()

    def test_subscription_validation(self):
        with self.assertRaises(feed.FeedError):
            feed.add_subscription(self.uid, "", "http://x/hook")
        with self.assertRaises(feed.FeedError):
            feed.add_subscription(self.uid, "n", "ftp://x")
        with self.assertRaises(feed.FeedError):
            feed.add_subscription(self.uid, "n", "http://x/hook", dataset="bad name")


class TestTokens(Base):
    def test_token_lifecycle_and_scopes(self):
        tok = tokens.add_token("node-a", "feed", self.uid)
        self.assertTrue(tok["token"].startswith("omni_"))
        self.assertEqual(tok["scopes"], ["feed:ingest", "feed:pull"])
        row = tokens.verify_token(tok["token"])
        self.assertIsNotNone(row)
        self.assertTrue(tokens.has_scope(row, "feed:ingest"))
        self.assertTrue(tokens.has_scope(row, "feed:pull"))
        self.assertFalse(tokens.has_scope(row, "bridge"))
        self.assertIsNone(tokens.verify_token("omni_wrong"))
        # 列表不回显明文/哈希
        listed = tokens.list_tokens(self.uid)
        self.assertEqual(len(listed), 1)
        self.assertNotIn("token", listed[0])
        self.assertNotIn("token_hash", listed[0])
        self.assertTrue(listed[0]["last_used_at"])
        # 别名展开与校验
        t2 = tokens.add_token("ext", ["browser"], self.uid)
        self.assertEqual(t2["scopes"], ["bridge"])
        with self.assertRaises(ValueError):
            tokens.add_token("x", "root", self.uid)
        with self.assertRaises(ValueError):
            tokens.add_token("", "bridge", self.uid)
        # 吊销
        self.assertTrue(tokens.revoke_token("node-a", self.uid))
        self.assertIsNone(tokens.verify_token(tok["token"]))
        self.assertFalse(tokens.revoke_token("node-a", self.uid))
        self.assertEqual(len(tokens.list_tokens(self.uid)), 2)
        # 归属隔离：别人不能吊销
        self.assertFalse(tokens.revoke_token("ext", 999))
        self.assertTrue(tokens.revoke_token(t2["id"], self.uid))


if __name__ == "__main__":
    unittest.main()
