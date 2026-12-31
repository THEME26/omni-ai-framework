"""每日简报生成、兜底、定时判断与 Web 接口测试（全隔离临时目录，不触碰真实数据）。"""
from __future__ import annotations

import http.cookiejar
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from omni import auth, config as cfg, intel, providers, store, web
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class DigestTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="omni-digest-test-")
        self._old_cfg = (cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR, cfg.CONFIG_DIR, cfg.WORKSPACE_DIR)
        cfg.DATA_DIR = Path(self.tmp)
        cfg.DB_PATH = cfg.DATA_DIR / "omni.db"
        cfg.BLOB_DIR = cfg.DATA_DIR / "blobs"
        cfg.CONFIG_DIR = Path(self.tmp) / "config"
        cfg.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        cfg.WORKSPACE_DIR = cfg.DATA_DIR / "workspace"
        self._old_env = dict(os.environ)
        os.environ.pop("OMNI_INTEL_DB", None)
        os.environ["OMNI_INTEL_AUTO_SEED"] = "0"
        os.environ.pop("OMNI_INTEL_DAILY_ENABLED", None)
        os.environ.pop("OMNI_INTEL_LLM_USER_ID", None)
        os.environ["OMNI_INTEL_DAILY_TIME"] = "07:00"
        store.init_db()
        intel.ensure_schema(seed=False)
        self.user = auth.create_user("digestuser", "pass123456", is_admin=True)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._old_env)
        cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR, cfg.CONFIG_DIR, cfg.WORKSPACE_DIR = self._old_cfg
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _ts(self, date_str: str, hm: str) -> float:
        from datetime import datetime
        y, m, d = map(int, date_str.split("-"))
        hh, mm = map(int, hm.split(":"))
        return datetime(y, m, d, hh, mm, tzinfo=intel.LOCAL_TZ).timestamp()

    def _seed_items(self, date_str: str) -> dict[str, float]:
        from datetime import datetime, timedelta
        base_day = datetime.strptime(date_str, "%Y-%m-%d")
        prev_day = (base_day - timedelta(days=1)).strftime("%Y-%m-%d")
        records = [
            {"url": "https://openai.com/news/outside-early", "title": "窗口外早报外条目Alpha", "summary": "不该进窗口",
             "company": "OpenAI", "category": "model", "published_at": f"{prev_day}T06:30:00+08:00", "is_official": True},
            {"url": "https://openai.com/news/noon-release", "title": "OpenAI 午间发布全新推理模型", "summary": "窗口内模型发布重点",
             "company": "OpenAI", "category": "model", "published_at": f"{prev_day}T12:00:00+08:00", "is_official": True},
            {"url": "https://www.anthropic.com/news/claude-morning", "title": "Anthropic 清晨模型安全更新", "summary": "窗口内清晨安全公告",
             "company": "Anthropic", "category": "announcement", "published_at": f"{date_str}T06:40:00+08:00", "is_official": True},
            {"url": "https://deepseek.com/news/late", "title": "DeepSeek 七点后发布条目", "summary": "晚于七点窗口外",
             "company": "DeepSeek", "category": "model", "published_at": f"{date_str}T07:40:00+08:00", "is_official": True},
            {"url": "https://qwen.ai/blog/exact7", "title": "七点整边界发布模型", "summary": "整点计入当天",
             "company": "Qwen", "category": "model", "published_at": f"{date_str}T07:00:00+08:00", "is_official": True},
        ]
        intel.upsert_items(records, source_id="test_digest")
        with intel._db() as conn:
            for rec, ts_v in zip(records, [self._ts(prev_day, "06:30"), self._ts(prev_day, "12:00"),
                                           self._ts(date_str, "06:40"), self._ts(date_str, "07:40"),
                                           self._ts(date_str, "07:00")]):
                conn.execute("UPDATE intel_items SET published_ts=?, discovered_at=? WHERE url=?",
                             (ts_v, self._ts(prev_day, "01:00"), rec["url"]))
        return {}


class TestDailyLogic(DigestTestBase):
    def test_due_auto_digest_boundaries(self):
        base = "2027-01-01"
        before = self._ts(base, "06:59") + 50
        exact = self._ts(base, "07:00")
        later = self._ts(base, "09:30")
        self.assertIsNone(intel.due_auto_digest(before, "07:00", "2026-12-31"))
        self.assertEqual(intel.due_auto_digest(exact, "07:00", "2026-12-31"), "2027-01-01")
        self.assertIsNone(intel.due_auto_digest(later, "07:00", "2027-01-01"))
        self.assertEqual(intel.due_auto_digest(later, "07:00", "2026-12-31"), "2027-01-01")  # 重启补跑
        # 自定义 08:30 计划
        self.assertIsNone(intel.due_auto_digest(exact, "08:30", ""))
        self.assertEqual(intel.due_auto_digest(self._ts(base, "08:30"), "08:30", ""), base)

    def test_schedule_env_validation(self):
        os.environ.pop("OMNI_INTEL_DAILY_ENABLED", None)
        self.assertFalse(intel.daily_enabled())
        self.assertFalse(intel.start_daily_scheduler())
        os.environ["OMNI_INTEL_DAILY_ENABLED"] = "1"
        self.assertTrue(intel.daily_enabled())
        os.environ["OMNI_INTEL_DAILY_TIME"] = "6:05"
        self.assertEqual(intel.daily_time_str(), "06:05")
        os.environ["OMNI_INTEL_DAILY_TIME"] = "25:99"
        self.assertEqual(intel.daily_time_str(), "07:00")

    def test_rule_digest_window_and_omni_task(self):
        dstr = "2027-01-01"
        prev = "2026-12-31"
        # 直接用昨天 12:00 与今天 06:40 作为窗口内条目
        self._seed_items(dstr)
        win_end = intel.schedule_ts_for_date(dstr, "07:00")
        d = intel.generate_digest(dstr, sync=False, triggered_by="schedule", use_llm=False, window_end_ts=win_end)
        self.assertEqual(d["digest_date"], dstr)
        self.assertEqual(d["generator"], "rule")
        self.assertEqual(d["status"], "rule")
        self.assertIn("2026-12-31T07:00:00", d["window_start"])
        self.assertIn("2027-01-01T07:00:00", d["window_end"])
        head_part, _, supp_part = d["markdown"].partition("近期重点回顾")
        self.assertIn("OpenAI 午间发布全新推理模型", head_part)
        self.assertIn("Anthropic 清晨模型安全更新", head_part)
        self.assertNotIn("窗口外早报外条目Alpha", head_part)      # 头条区绝不混窗口外旧条目
        self.assertIn("窗口外早报外条目Alpha", supp_part)           # 近7天补充区合理回顾
        self.assertNotIn("DeepSeek 七点后发布条目", d["markdown"])  # 晚于 7 点 cutoff 的不进今天任何部分
        self.assertEqual(d["stats"]["published_in_window"], 2)
        # 恰好 07:00:00 发布属于下一个早报窗口 [今日07:00, 明日07:00)，互不重复
        self.assertNotIn("七点整边界发布模型", d["markdown"])
        d_next = intel.generate_digest("2027-01-02", sync=False, triggered_by="schedule", use_llm=False,
                                       window_end_ts=intel.schedule_ts_for_date("2027-01-02", "07:00"))
        self.assertIn("七点整边界发布模型", d_next["markdown"])
        # 清理该日期，避免影响后续幂等计数断言
        with intel._db() as conn:
            conn.execute("DELETE FROM intel_digests WHERE digest_date='2027-01-02'")

        # 同步进 omni 工作台的任务为 done 且产物正文一致
        self.assertTrue(d["omni_task_id"].startswith("digest_20270101_"))
        t = store.get_task(d["omni_task_id"])
        self.assertIsNotNone(t)
        self.assertEqual(t["status"], "done")
        self.assertTrue(t["artifact_asset"])
        self.assertEqual(store.asset_text(t["artifact_asset"]), d["markdown"])

        # 同日幂等：重复生成不新增行、复用任务
        created = d["created_at"]
        time.sleep(0.02)
        d2 = intel.generate_digest(dstr, sync=False, triggered_by="schedule", use_llm=False, window_end_ts=win_end)
        self.assertEqual(d2["omni_task_id"], d["omni_task_id"])
        self.assertAlmostEqual(d2["created_at"], created, places=4)
        self.assertEqual(len(intel.list_digests()), 1)
        self.assertEqual(store.asset_text(store.get_task(d2["omni_task_id"])["artifact_asset"]), d2["markdown"])

    def test_empty_window_digest(self):
        d = intel.generate_digest("2027-01-01", use_llm=True, triggered_by="manual",
                                  window_end_ts=self._ts("2027-01-01", "07:00"))
        self.assertEqual(d["status"], "rule")
        self.assertIn("暂无新发布", d["markdown"])
        self.assertEqual(d["stats"]["published_in_window"], 0)


    def test_fresh_enough_no_supplement(self):
        prev = "2026-12-31"
        recs = [{"url": f"https://example.com/news/{i}", "title": f"窗口内新发条目编号{i}",
                 "summary": f"摘要{i}", "company": "OpenAI", "category": "product",
                 "published_at": f"{prev}T12:00:00+08:00"} for i in range(9)]
        recs.append({"url": "https://example.com/old", "title": "两周前旧闻不应出现",
                     "summary": "旧", "company": "OpenAI", "category": "model",
                     "published_at": "2026-12-10T12:00:00+08:00"})
        intel.upsert_items(recs, source_id="test")
        d = intel.generate_digest("2027-01-01", use_llm=False,
                                  window_end_ts=self._ts("2027-01-01", "07:00"))
        self.assertEqual(d["stats"]["published_in_window"], 9)
        self.assertEqual(d["stats"]["supplement_count"], 0)
        self.assertNotIn("两周前旧闻不应出现", d["markdown"])
        self.assertIn("窗口内新发条目编号0", d["markdown"])

    def test_tick_scheduler_auto_at_7am_despite_manual(self):
        dstr = "2027-01-01"
        # 00:30 手动预生成今天简报：不应写入 last_auto_digest_date
        manual = intel.generate_digest(dstr, sync=False, use_llm=False)
        self.assertEqual(intel._kv_get("last_auto_digest_date", ""), "")
        # 00:35 定时检查不触发
        with mock.patch.object(intel, "sync_sources", return_value={"ok": True}) as sync_mock:
            self.assertIsNone(intel.tick_daily_scheduler(self._ts(dstr, "00:35")))
            self.assertEqual(intel._kv_get("last_auto_digest_date", ""), "")
            # 07:00 准时触发（窗口严格到当天 07:00）
            triggered = intel.tick_daily_scheduler(self._ts(dstr, "07:00") + 3)
            self.assertEqual(triggered, dstr)
            self.assertEqual(intel._kv_get("last_auto_digest_date", ""), dstr)
            self.assertTrue(sync_mock.called)
            d = intel.get_digest(dstr)
            self.assertEqual(d["triggered_by"], "schedule")
            self.assertIn("2027-01-01T07:00:00", d["window_end"])
            # 同一天再次检查不会重复跑
            sync_mock.reset_mock()
            self.assertIsNone(intel.tick_daily_scheduler(self._ts(dstr, "07:05")))
            self.assertFalse(sync_mock.called)

    def _fake_reg(self):
        spec = SimpleNamespace(provider="dashscope", model="qwen-test", ref="dashscope/qwen-test")
        return SimpleNamespace(tiers={"weak": spec})

    def test_llm_digest_success(self):
        self._seed_items("2027-01-01")
        fake_text = "## 今日一句话\n\n模型竞争加速，推理能力成为主战场。\n\n## 今日头条\n- **[OpenAI 午间发布全新推理模型](https://openai.com/news/noon-release)**：在复杂推理基准与工具调用上显著提升，是今日最值得关注的发布。\n\n## 模型与开源\n- Anthropic 同步更新安全机制，行业整体向可靠性与长上下文方向演进，开发者生态持续活跃。"
        with mock.patch.object(cfg, "load_registry", return_value=self._fake_reg()), \
             mock.patch.object(cfg, "provider_key_available", return_value=True), \
             mock.patch.object(providers, "chat", return_value=SimpleNamespace(text=fake_text, model="qwen-test")) as pc:
            d = intel.generate_digest("2027-01-01", use_llm=True,
                                      window_end_ts=self._ts("2027-01-01", "07:00"))
        self.assertEqual(d["status"], "ok")
        self.assertEqual(d["generator"], "llm:qwen-test")
        self.assertIn("## 今日一句话", d["markdown"])
        self.assertIn(d["digest_date"] + " AI 公司动向与公告简报", d["markdown"])
        self.assertEqual(pc.call_args.kwargs.get("enable_thinking"), False)

    def test_llm_failure_falls_back_to_rule(self):
        self._seed_items("2027-01-01")
        with mock.patch.object(cfg, "load_registry", return_value=self._fake_reg()), \
             mock.patch.object(cfg, "provider_key_available", return_value=True), \
             mock.patch.object(providers, "chat", side_effect=providers.ProviderError("401 invalid api key")):
            d = intel.generate_digest("2027-01-01", use_llm=True,
                                      window_end_ts=self._ts("2027-01-01", "07:00"))
        self.assertEqual(d["status"], "fallback")
        self.assertEqual(d["generator"], "rule")
        self.assertIn("ProviderError", d["error"])
        self.assertIn("一、今日速览", d["markdown"])

    def test_no_key_auto_rule_without_error(self):
        self._seed_items("2027-01-01")
        with mock.patch.object(cfg, "load_registry", return_value=self._fake_reg()), \
             mock.patch.object(cfg, "provider_key_available", return_value=False), \
             mock.patch.object(providers, "chat", side_effect=AssertionError("should not call LLM")):
            d = intel.generate_digest("2027-01-01", use_llm=True,
                                      window_end_ts=self._ts("2027-01-01", "07:00"))
        self.assertEqual(d["status"], "rule")
        self.assertEqual(d["error"], "")
        self.assertEqual(d["generator"], "rule")

    def test_run_digest_async_tracks_state(self):
        real_gen = intel.generate_digest
        done = threading.Event()

        def fake_gen(*a, **kw):
            d = real_gen(*a, **kw)
            done.set()
            return d

        with mock.patch.object(intel, "generate_digest", side_effect=fake_gen):
            r = intel.run_digest_async(sync=False, use_llm=False, date_str="2027-01-01")
            self.assertTrue(r["started"])
            self.assertTrue(intel.daily_status()["generating"])
            self.assertTrue(done.wait(5))
            for _ in range(50):
                if not intel.daily_status()["generating"]:
                    break
                time.sleep(0.05)
            self.assertFalse(intel.daily_status()["generating"])
            self.assertIsNotNone(intel.get_digest("2027-01-01"))


class TestDigestWeb(DigestTestBase):
    def setUp(self) -> None:
        super().setUp()
        web._login_fails.clear()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.cj = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cj), _NoRedirect())

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def _req(self, method: str, path: str, body=None, csrf: bool = True):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if csrf and body is not None:
            headers["X-Requested-With"] = "omni"
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers, method=method)
        try:
            r = self.opener.open(req, timeout=15)
            return r.status, json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")

    def _login(self) -> None:
        st, _ = self._req("POST", "/api/auth/login", {"username": "digestuser", "password": "pass123456"}, csrf=False)
        self.assertEqual(st, 200)

    def test_public_reads_and_protected_writes(self):
        st, r = self._req("GET", "/api/intel/digests")
        self.assertEqual(st, 200)
        self.assertTrue(r["ok"])
        self.assertEqual(r["digests"], [])

        st, r = self._req("GET", "/api/intel/digest/latest")
        self.assertEqual(st, 200)
        self.assertIsNone(r["digest"])
        self.assertEqual(r["status"]["daily_time"], "07:00")

        st, _ = self._req("GET", "/api/intel/digest/status")
        self.assertEqual(st, 200)
        st, _ = self._req("GET", "/api/intel/digests/2099-01-01")
        self.assertEqual(st, 404)

        # 未登录不能触发
        st, _ = self._req("POST", "/api/intel/digest/run", {"wait": True, "sync": False, "use_llm": False})
        self.assertEqual(st, 401)

        # 登录后 CSRF + 会话可同步生成
        self._login()
        self._seed_items("2027-01-01")
        st, r = self._req("POST", "/api/intel/digest/run", {"wait": True, "sync": False, "use_llm": False})
        self.assertEqual(st, 200, r)
        self.assertTrue(r["ok"])
        self.assertEqual(r["digest"]["digest_date"], datetime_today_str())

        # 公开接口立刻可读
        st, r = self._req("GET", "/api/intel/digests/" + r["digest"]["digest_date"])
        self.assertEqual(st, 200)
        self.assertIn("一、今日速览", r["digest"]["markdown"])

        # 非法日期参数
        st, _ = self._req("POST", "/api/intel/digest/run", {"date": "not-a-date", "wait": True}, csrf=True)
        self.assertEqual(st, 400)


def datetime_today_str() -> str:
    from datetime import datetime
    return datetime.now(tz=intel.LOCAL_TZ).strftime("%Y-%m-%d")


if __name__ == "__main__":
    unittest.main()
