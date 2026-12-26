"""oct 自主循环、动作解析、策略校验、预算门禁与断点恢复的单元测试（不调用网络）。"""
from __future__ import annotations

import copy
import json
import re
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from omni import config as cfg
from omni import evaluator, kernel, orchestrator, providers, store
from omni.config import ModelSpec, Registry

REG = Registry(
    tiers={
        "strong": ModelSpec("strong", "fake", "m-strong"),
        "mid": ModelSpec("mid", "fake", "m-mid"),
        "weak": ModelSpec("weak", "fake", "m-weak"),
    },
    providers={"fake": {"base_url": "http://127.0.0.1:1", "api_key_env": ""}},
)


class FakeComplete:
    """按系统提示路由：oct 返回脚本化动作，评审返回分数，子 agent 返回成果文本。"""

    def __init__(self, actions, judge_scores=None, subagent_reply=None, compress_reply="压缩摘要"):
        self.actions = list(actions)
        self.scores = list(judge_scores or [8.0])
        self.subagent_reply = subagent_reply
        self.compress_reply = compress_reply
        self.calls: list[str] = []
        self.oct_users: list[str] = []
        self.judge_users: list[str] = []
        self.subagent_users: list[str] = []
        self.subagent_tiers: list[str] = []
        self.subagent_kwargs: list[dict] = []
        self.compress_users: list[str] = []
        self.judge_i = 0
        self.oct_i = 0

    def __call__(self, registry, tier, messages, temperature=0.7, **kw):
        system = messages[0]["content"]
        if "orchestrator（oct）" in system:
            self.calls.append("oct")
            self.oct_users.append(messages[1]["content"])
            a = self.actions[min(self.oct_i, len(self.actions) - 1)]
            self.oct_i += 1
            if callable(a):
                a = a(messages[1]["content"])
            text = a if isinstance(a, str) else json.dumps(a, ensure_ascii=False)
        elif "独立评审" in system:
            self.calls.append("judge")
            self.judge_users.append(messages[1]["content"])
            s = self.scores[min(self.judge_i, len(self.scores) - 1)]
            self.judge_i += 1
            if isinstance(s, dict):
                text = json.dumps({"score": s["score"], "reason": s.get("reason", "符合")}, ensure_ascii=False)
            else:
                text = '{"score": %s, "reason": "符合"}' % s
        elif "子 agent" in system:
            self.calls.append("subagent")
            self.subagent_users.append(messages[1]["content"])
            self.subagent_tiers.append(tier)
            self.subagent_kwargs.append(dict(kw))
            if callable(self.subagent_reply):
                text = self.subagent_reply(messages[1]["content"])
            elif self.subagent_reply is not None:
                text = self.subagent_reply
            else:
                name = ""
                for line in messages[1]["content"].splitlines():
                    if line.startswith("你的任务："):
                        name = line[len("你的任务："):]
                text = f"{name}的成果"
        elif "压缩器" in system:
            self.calls.append("compress")
            self.compress_users.append(messages[1]["content"])
            text = self.compress_reply
        else:
            self.calls.append("other")
            text = "其他"
        return providers.ChatResult(
            text=text, model=f"fake/{tier}", prompt_tokens=10, completion_tokens=5, latency_ms=1
        )


def _asset_ids(text: str) -> list[str]:
    return re.findall(r"a_[0-9a-f]{10}", text)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omni_test_"))
        self._old = (cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR)
        cfg.DATA_DIR = self.tmp
        cfg.DB_PATH = self.tmp / "t.db"
        cfg.BLOB_DIR = self.tmp / "blobs"
        self.policy = cfg.load_policy()
        self.roles = cfg.load_roles()

    def tearDown(self):
        cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_task(
        self,
        fake,
        *,
        dial="quick",
        budget_tokens=None,
        policy=None,
        dispatch="auto",
        pattern=None,
        agents=None,
        requirement="写一段关于城市绿化的说明",
    ):
        return orchestrator.run(
            requirement,
            dial,
            budget_tokens=budget_tokens,
            dispatch=dispatch,
            pattern=pattern,
            agents=agents,
            registry=REG,
            policy=policy or self.policy,
            roles=self.roles,
            complete=fake,
            async_sidecar=False,
        )

    def run_quick(self, fake, **kw):
        kw.setdefault("dial", "quick")
        return self.run_task(fake, **kw)

    def resume(self, task_id, answer, fake, policy=None):
        return orchestrator.resume(
            task_id,
            answer,
            registry=REG,
            policy=policy or self.policy,
            roles=self.roles,
            complete=fake,
            async_sidecar=False,
        )


class TestKernel(Base):
    def test_current_policy_and_roles_valid(self):
        kernel.validate_policy(self.policy, REG, self.roles)

    def test_reject_missing_or_bad_roles(self):
        for key in ("oct", "subagent", "compressor"):
            roles = copy.deepcopy(self.roles)
            roles.pop(key)
            with self.assertRaises(kernel.PolicyError):
                kernel.validate_policy(self.policy, REG, roles)
        roles = copy.deepcopy(self.roles)
        roles["oct"]["tier"] = "super"
        with self.assertRaises(kernel.PolicyError):
            kernel.validate_policy(self.policy, REG, roles)
        roles = copy.deepcopy(self.roles)
        roles["subagent"]["system"] = "  "
        with self.assertRaises(kernel.PolicyError):
            kernel.validate_policy(self.policy, REG, roles)
        roles = copy.deepcopy(self.roles)
        roles["subagent"]["max_tokens"] = 12000
        with self.assertRaises(kernel.PolicyError):
            kernel.validate_policy(self.policy, REG, roles)

    def test_reject_bad_dials(self):
        bad = copy.deepcopy(self.policy)
        bad["dials"]["quick"]["evaluators"] = 9
        with self.assertRaises(kernel.PolicyError):
            kernel.validate_policy(bad, REG, self.roles)
        bad = copy.deepcopy(self.policy)
        bad["dials"]["quick"]["evaluators"] = 0
        with self.assertRaises(kernel.PolicyError):
            kernel.validate_policy(bad, REG, self.roles)
        bad = copy.deepcopy(self.policy)
        bad["dials"]["quick"] = {}
        with self.assertRaises(kernel.PolicyError):
            kernel.validate_policy(bad, REG, self.roles)

    def test_reject_bad_budget_and_pass(self):
        bad = copy.deepcopy(self.policy)
        bad["budget"]["warn_ratio"] = 0
        with self.assertRaises(kernel.PolicyError):
            kernel.validate_policy(bad, REG, self.roles)
        bad = copy.deepcopy(self.policy)
        bad["budget"]["default_tokens"] = 0
        with self.assertRaises(kernel.PolicyError):
            kernel.validate_policy(bad, REG, self.roles)
        bad = copy.deepcopy(self.policy)
        bad["pass"] = 11
        with self.assertRaises(kernel.PolicyError):
            kernel.validate_policy(bad, REG, self.roles)

    def test_reject_bad_oct(self):
        bad = copy.deepcopy(self.policy)
        bad["oct"] = "不是对象"
        with self.assertRaises(kernel.PolicyError):
            kernel.validate_policy(bad, REG, self.roles)
        ok = copy.deepcopy(self.policy)
        ok.pop("oct", None)
        kernel.validate_policy(ok, REG, self.roles)
        ok["oct"] = {}
        kernel.validate_policy(ok, REG, self.roles)

    def test_budget_tracking(self):
        b = kernel.Budget(limit_tokens=100, warn_ratio=0.8)
        b.add(30, 20)
        self.assertEqual(b.spent_tokens, 50)
        self.assertEqual(b.calls, 1)
        self.assertFalse(b.near_limit())
        self.assertEqual(b.remaining, 50)
        b.add(30, 10)
        self.assertTrue(b.near_limit())
        self.assertEqual(b.remaining, 10)
        b2 = kernel.Budget.from_dict(b.to_dict())
        self.assertEqual((b2.limit_tokens, b2.spent_tokens, b2.calls), (100, 90, 2))

    def test_parse_action_basic(self):
        a = kernel.parse_action('{"action":"answer","text":"你好"}')
        self.assertEqual((a.name, a.args["text"]), ("answer", "你好"))
        a = kernel.parse_action('前缀文字\n```json\n{"action":"propose_plan","plan":"先调研再成文","reason":"对齐"}\n```')
        self.assertEqual(a.name, "propose_plan")
        self.assertEqual(a.args["plan"], "先调研再成文")
        self.assertEqual(a.args["reason"], "对齐")
        self.assertIsNone(kernel.parse_action('{"action":"answer","text":""}'))
        self.assertIsNone(kernel.parse_action('{"action":"propose_plan"}'))
        self.assertIsNone(kernel.parse_action('{"action":"fly","text":"x"}'))
        self.assertIsNone(kernel.parse_action("完全不是 JSON"))
        self.assertIsNone(kernel.parse_action('{"action": "answer", "text": "截断'))

    def test_parse_action_nested_json_and_braces_in_text(self):
        a = kernel.parse_action('{"action":"answer","text":"含 {花括号} 与 \\"引号\\" 的文本"}')
        self.assertEqual(a.args["text"], '含 {花括号} 与 "引号" 的文本')
        raw = json.dumps(
            {"action": "spawn_swarm", "reason": "多路", "tasks": [{"name": "甲", "task": "做A", "tier": "strong"}]},
            ensure_ascii=False,
        )
        a = kernel.parse_action("说明文字 " + raw + " 结尾文字")
        self.assertEqual(a.name, "spawn_swarm")
        self.assertEqual(a.args["tasks"], [{"name": "甲", "task": "做A", "tier": "strong"}])

    def test_parse_action_spawn_variants(self):
        a = kernel.parse_action('{"action":"spawn_swarm","tasks":[{"name":"甲","focus":"列要点"},{"name":"","task":"x"},{"name":"乙","task":"查证","tier":"strong"}]}')
        self.assertEqual([t["name"] for t in a.args["tasks"]], ["甲", "乙"])
        self.assertEqual(a.args["tasks"][0]["task"], "列要点")
        self.assertEqual(a.args["tasks"][0].get("tier"), None)
        a = kernel.parse_action('{"action":"spawn_swarm","roles":[{"name":"甲","task":"干活"}]}')
        self.assertEqual(a.args["tasks"][0]["name"], "甲")
        a = kernel.parse_action(
            '{"action":"spawn_swarm","tasks":[{"name":"甲","task":"整合","assets":["a_1111111111","a_1111111111",7]}]}'
        )
        self.assertEqual(a.args["tasks"][0]["assets"], ["a_1111111111", "7"])
        a = kernel.parse_action(
            '{"action":"spawn_swarm","tasks":['
            '{"name":"甲","task":"写","max_tokens":6000},'
            '{"name":"乙","task":"查","max_tokens":"4000"},'
            '{"name":"丙","task":"改","max_tokens":0},'
            '{"name":"丁","task":"删","max_tokens":"abc"},'
            '{"name":"戊","task":"默认"}]}'
        )
        ts = a.args["tasks"]
        self.assertEqual(ts[0]["max_tokens"], 6000)
        self.assertEqual(ts[1]["max_tokens"], 4000)
        for item in ts[2:]:
            self.assertNotIn("max_tokens", item)
        self.assertIsNone(kernel.parse_action('{"action":"spawn_swarm","tasks":[]}'))
        self.assertIsNone(kernel.parse_action('{"action":"spawn_swarm"}'))

    def test_parse_action_evaluate_and_ask_and_deliver(self):
        a = kernel.parse_action('{"action":"evaluate","assets":["a_1111111111","a_1111111111","a_2222222222"]}')
        self.assertEqual(a.args["assets"], ["a_1111111111", "a_2222222222"])
        a = kernel.parse_action('{"action":"evaluate","candidates":"a_1111111111"}')
        self.assertEqual(a.args["assets"], ["a_1111111111"])
        self.assertIsNone(kernel.parse_action('{"action":"evaluate","assets":[]}'))
        a = kernel.parse_action('{"action":"ask_user","question":"选哪个方向？"}')
        self.assertEqual(a.args["question"], "选哪个方向？")
        self.assertEqual((a.args["options"], a.args["recommended"]), ([], ""))
        self.assertIsNone(kernel.parse_action('{"action":"ask_user"}'))
        a = kernel.parse_action('{"action":"deliver"}')
        self.assertEqual(a.name, "deliver")
        self.assertEqual((a.args["asset_id"], a.args["text"]), ("", ""))
        a = kernel.parse_action('{"action":"deliver","asset_id":"a_1111111111","reason":"最佳"}')
        self.assertEqual(a.args["asset_id"], "a_1111111111")
        a = kernel.parse_action('{"action":"deliver","text":"直接交出"}')
        self.assertEqual(a.args["text"], "直接交出")
        a = kernel.parse_action('{"action":"use_pattern","pattern":"数据优先","reason":"契合"}')
        self.assertEqual((a.name, a.args["pattern"], a.args["reason"]), ("use_pattern", "数据优先", "契合"))
        a = kernel.parse_action('{"action":"use_pattern","name":"p_0123456789"}')
        self.assertEqual(a.args["pattern"], "p_0123456789")
        self.assertIsNone(kernel.parse_action('{"action":"use_pattern"}'))

    def test_parse_action_ask_user_options(self):
        a = kernel.parse_action(
            json.dumps(
                {
                    "action": "ask_user",
                    "question": "选哪个？",
                    "options": ["A", {"label": "B"}, "A", ""],
                    "recommended": "B",
                },
                ensure_ascii=False,
            )
        )
        self.assertEqual(a.args["options"], ["A", "B"])
        self.assertEqual(a.args["recommended"], "B")
        a = kernel.parse_action('{"action":"ask_user","question":"q","options":"仅一个","recommended":0}')
        self.assertEqual((a.args["options"], a.args["recommended"]), (["仅一个"], "仅一个"))
        a = kernel.parse_action('{"action":"ask_user","question":"q","options":["A","B"],"recommended":"不在选项里"}')
        self.assertEqual(a.args["recommended"], "")
        a = kernel.parse_action('{"action":"ask_user","question":"q","default":"A","options":["A","B"]}')
        self.assertEqual(a.args["recommended"], "A")
        a = kernel.parse_action(
            json.dumps({"action": "ask_user", "question": "q", "options": [f"o{i}" for i in range(8)]})
        )
        self.assertEqual(len(a.args["options"]), 4)
        a = kernel.parse_action('{"action":"ask_user","question":"q","options":["A"],"recommended":true}')
        self.assertEqual(a.args["recommended"], "")
        self.assertIsNone(kernel.parse_action('{"action":"ask_user","question":""}'))

    def test_parse_action_no_list_caps(self):
        tasks = [{"name": f"角色{i}", "task": f"任务{i}"} for i in range(20)]
        a = kernel.parse_action(json.dumps({"action": "spawn_swarm", "tasks": tasks}, ensure_ascii=False))
        self.assertEqual(len(a.args["tasks"]), 20)
        refs = [f"a_{i:010d}" for i in range(6)]
        a = kernel.parse_action(json.dumps({"action": "spawn_swarm", "tasks": [{"name": "甲", "task": "x", "assets": refs}]}))
        self.assertEqual(a.args["tasks"][0]["assets"], refs)
        ids = [f"a_{i:010d}" for i in range(10)]
        a = kernel.parse_action(json.dumps({"action": "evaluate", "assets": ids}))
        self.assertEqual(a.args["assets"], ids)


class TestAssets(Base):
    def test_dedupe_and_promote(self):
        store.init_db()
        a = store.put_asset("同一段内容", source="ai", state="已生成")
        b = store.put_asset("同一段内容", source="ai", state="已生成")
        self.assertEqual(a, b)
        c = store.promote_asset(a, "已校验")
        self.assertNotEqual(a, c)
        old, new = store.get_asset(a), store.get_asset(c)
        self.assertEqual(old["state"], "已生成")
        self.assertEqual(new["state"], "已校验")
        self.assertEqual(new["parent_id"], a)
        self.assertEqual(new["sha256"], old["sha256"])
        self.assertEqual(len(store.list_assets()), 2)


class TestEvaluatorParse(unittest.TestCase):
    def test_parse_variants(self):
        self.assertEqual(evaluator.parse_score('{"score": 8.5, "reason": "好"}')[0], 8.5)
        self.assertEqual(evaluator.parse_score("score: 7")[0], 7.0)
        self.assertEqual(evaluator.parse_score('{"score": 15}')[0], 10.0)
        s, _ = evaluator.parse_score("完全无法解析的文本")
        self.assertIsNone(s)

    def test_aggregate_skips_missing(self):
        js = [
            evaluator.JudgeScore("a", "m", 8.0, ""),
            evaluator.JudgeScore("b", "m", None, "err"),
        ]
        self.assertAlmostEqual(evaluator.aggregate(js, [{"weight": 0.5}, {"weight": 0.5}]), 8.0)


class TestOctLoop(Base):
    def test_direct_answer(self):
        fake = FakeComplete([{"action": "answer", "text": "直接回答：绿化靠遮荫与蒸腾降温。", "reason": "简单"}])
        res = self.run_quick(fake)
        self.assertEqual(res.status, "done")
        self.assertEqual(res.rounds, 1)
        self.assertIsNone(res.final_score)
        self.assertEqual(res.artifact_text, "直接回答：绿化靠遮荫与蒸腾降温。")
        self.assertEqual(store.get_asset(res.artifact_asset_id)["state"], "已生成")
        self.assertEqual(fake.calls, ["oct"])
        dtypes = [d["dtype"] for d in store.task_decisions(res.task_id)]
        self.assertEqual(dtypes, ["route", "oct", "emit"])
        task = store.get_task(res.task_id)
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["artifact_asset"], res.artifact_asset_id)
        self.assertGreater(task["spent_tokens"], 0)

    def test_plan_align_then_free_text_deliver(self):
        fake = FakeComplete(
            [
                {"action": "propose_plan", "plan": "1. 调研 2. 成文", "reason": "先对齐"},
                {"action": "deliver", "text": "按新方向完成的回答"},
            ]
        )
        res = self.run_quick(fake)
        self.assertEqual(res.status, "waiting")
        self.assertIn("1. 调研 2. 成文", res.question)
        self.assertEqual(res.rounds, 1)
        task = store.get_task(res.task_id)
        self.assertEqual(task["status"], "waiting")
        self.assertIn("计划确认", task["question"])
        kinds = [a["meta"].get("kind") for a in store.list_assets()]
        self.assertIn("plan", kinds)

        res2 = self.resume(res.task_id, "方向改成口语化", fake)
        self.assertEqual(res2.status, "done")
        self.assertEqual(res2.rounds, 2)
        self.assertEqual(res2.artifact_text, "按新方向完成的回答")
        self.assertIn("方向改成口语化", fake.oct_users[-1])
        self.assertIn("当前计划", fake.oct_users[-1])
        self.assertIn("1. 调研 2. 成文", fake.oct_users[-1])
        t2 = store.get_task(res.task_id)
        self.assertEqual(t2["status"], "done")
        self.assertEqual(t2["budget_tokens"], 40000)
        decisions = [(d["dtype"], d["choice"]) for d in store.task_decisions(res.task_id)]
        self.assertIn(("user_answer", "reply"), decisions)

    def test_multi_round_alignment(self):
        fake = FakeComplete(
            [
                {"action": "propose_plan", "plan": "初版计划"},
                {"action": "propose_plan", "plan": "修订计划"},
                {"action": "answer", "text": "对齐后作答"},
            ]
        )
        res = self.run_quick(fake)
        self.assertEqual(res.status, "waiting")
        res2 = self.resume(res.task_id, "第一轮意见：补数据", fake)
        self.assertEqual(res2.status, "waiting")
        self.assertIn("修订计划", res2.question)
        self.assertIn("第一轮意见：补数据", fake.oct_users[-1])
        res3 = self.resume(res.task_id, "第二轮意见：可以执行", fake)
        self.assertEqual(res3.status, "done")
        self.assertEqual(res3.rounds, 3)
        self.assertIn("第二轮意见：可以执行", fake.oct_users[-1])
        self.assertIn("第一轮意见：补数据", fake.oct_users[-1])
        self.assertEqual(store.get_task(res.task_id)["budget_tokens"], 40000)

    def test_spawn_swarm_then_deliver_asset(self):
        def pick_first(msg):
            return {"action": "deliver", "asset_id": _asset_ids(msg)[0]}

        fake = FakeComplete(
            [
                {
                    "action": "spawn_swarm",
                    "tasks": [
                        {"name": "甲", "task": "列要点"},
                        {"name": "乙", "task": "查数据", "tier": "strong"},
                        {"name": "丙", "task": "写初稿", "tier": "weak"},
                    ],
                },
                pick_first,
            ]
        )
        res = self.run_quick(fake)
        self.assertEqual(res.status, "done")
        self.assertEqual(res.artifact_text, "甲的成果")
        self.assertEqual(fake.calls, ["oct", "subagent", "subagent", "subagent", "oct"])
        self.assertEqual(
            fake.subagent_tiers, [self.roles["subagent"]["tier"], "strong", "weak"]
        )
        ds = store.task_decisions(res.task_id)
        sub_ds = [d for d in ds if d["dtype"] == "subagent"]
        self.assertEqual([d["choice"] for d in sub_ds], ["甲", "乙", "丙"])
        req_asset = next(a for a in store.list_assets() if a["state"] == "原始")
        for d in sub_ds:
            a = store.get_asset(d["detail"]["asset"])
            self.assertEqual(a["parent_id"], req_asset["id"])
            self.assertEqual(a["meta"]["kind"], "subagent")
        self.assertIn("甲的成果", fake.oct_users[-1])
        self.assertIn("乙的成果", fake.oct_users[-1])
        self.assertIn("丙的成果", fake.oct_users[-1])

    def test_spawn_assets_injected_full_text(self):
        long_text = "甲" * 2500 + "TAIL_MARKER"

        def merge_action(msg):
            return {
                "action": "spawn_swarm",
                "tasks": [{"name": "整合", "task": "合并为终稿", "assets": [_asset_ids(msg)[0]]}],
            }

        def reply(content):
            if "你的任务：整合" in content:
                return "整合后的终稿"
            return long_text

        fake = FakeComplete(
            [
                {"action": "spawn_swarm", "tasks": [{"name": "初稿", "task": "写初稿"}]},
                merge_action,
                {"action": "deliver"},
            ],
            subagent_reply=reply,
        )
        res = self.run_quick(fake)
        self.assertEqual(res.status, "done")
        self.assertEqual(res.artifact_text, "整合后的终稿")
        self.assertEqual(fake.calls.count("subagent"), 2)
        self.assertIn("指定素材：", fake.subagent_users[1])
        self.assertIn("TAIL_MARKER", fake.subagent_users[1])
        self.assertNotIn("TAIL_MARKER", fake.oct_users[1])

    def test_spawn_token_limit_decided_per_task(self):
        fake = FakeComplete(
            [
                {
                    "action": "spawn_swarm",
                    "tasks": [
                        {"name": "甲", "task": "a", "max_tokens": 6000},
                        {"name": "乙", "task": "b"},
                    ],
                },
                {"action": "answer", "text": "结束"},
            ]
        )
        res = self.run_quick(fake)
        self.assertEqual(res.status, "done")
        self.assertEqual(len(fake.subagent_kwargs), 2)
        self.assertEqual(fake.subagent_kwargs[0].get("max_tokens"), 6000)
        self.assertIsNone(fake.subagent_kwargs[1].get("max_tokens"))
        sub_ds = [d for d in store.task_decisions(res.task_id) if d["dtype"] == "subagent"]
        self.assertEqual(sub_ds[0]["detail"]["max_tokens"], 6000)
        self.assertIsNone(sub_ds[1]["detail"]["max_tokens"])

    def test_long_subagent_output_auto_compressed(self):
        long_text = "长文段落内容" * 800  # 4800 字，超过压缩阈值

        def deliver_first(msg):
            return {"action": "deliver", "asset_id": _asset_ids(msg)[0]}

        fake = FakeComplete(
            [
                {"action": "spawn_swarm", "tasks": [{"name": "长文", "task": "写长文"}]},
                deliver_first,
            ],
            subagent_reply=long_text,
            compress_reply="压缩摘要：保留核心要点",
        )
        res = self.run_quick(fake)
        self.assertEqual(res.status, "done")
        self.assertEqual(fake.calls, ["oct", "subagent", "compress", "oct"])
        self.assertEqual(fake.subagent_kwargs[0].get("max_tokens"), None)
        # oct 看到摘要，不塞入全文
        self.assertIn("压缩摘要：保留核心要点", fake.oct_users[-1])
        self.assertIn("自动压缩摘要", fake.oct_users[-1])
        self.assertNotIn("长文段落内容" * 30, fake.oct_users[-1])
        # 原文完整保留，交付取全文
        self.assertEqual(res.artifact_text, long_text)
        aid = res.artifact_asset_id
        self.assertEqual(store.asset_text(aid), long_text)
        self.assertEqual(store.get_asset(aid)["meta"]["digest"], "压缩摘要：保留核心要点")
        comp = [d for d in store.task_decisions(res.task_id) if d["dtype"] == "compress"]
        self.assertEqual(len(comp), 1)
        self.assertIn("→", comp[0]["reason"])

    def test_long_referenced_asset_uses_digest_when_over_budget(self):
        long_text = "超长素材正文" * 2600 + "TAIL_ONLY_MARKER"  # 15608 字，超过 14000 字注入上限

        def merge_action(msg):
            return {
                "action": "spawn_swarm",
                "tasks": [{"name": "整合", "task": "合并", "assets": [_asset_ids(msg)[0]]}],
            }

        def reply(content):
            if "你的任务：整合" in content:
                return "整合后的终稿"
            return long_text

        fake = FakeComplete(
            [
                {"action": "spawn_swarm", "tasks": [{"name": "初稿", "task": "写初稿"}]},
                merge_action,
                {"action": "deliver"},
            ],
            subagent_reply=reply,
            compress_reply="超长稿摘要",
        )
        res = self.run_quick(fake)
        self.assertEqual(res.status, "done")
        self.assertEqual(fake.calls.count("compress"), 1)
        merge_prompt = fake.subagent_users[1]
        self.assertIn("超长稿摘要", merge_prompt)
        self.assertIn("自动压缩摘要", merge_prompt)
        self.assertNotIn("TAIL_ONLY_MARKER", merge_prompt)
        self.assertEqual(res.artifact_text, "整合后的终稿")

    def test_spawn_empty_output_not_stored(self):
        fake = FakeComplete(
            [
                {"action": "spawn_swarm", "tasks": [{"name": "空稿", "task": "写"}]},
                {"action": "answer", "text": "改用直接回答"},
            ],
            subagent_reply="",
        )
        res = self.run_quick(fake)
        self.assertEqual(res.status, "done")
        self.assertEqual(res.artifact_text, "改用直接回答")
        kinds = [a["meta"].get("kind") for a in store.list_assets() if a["source"] == "ai"]
        self.assertNotIn("subagent", kinds)
        self.assertIn("输出为空", fake.oct_users[-1])

    def test_spawn_no_agent_cap(self):
        tasks = [{"name": f"角色{i:02d}", "task": f"子任务{i}"} for i in range(20)]
        fake = FakeComplete(
            [{"action": "spawn_swarm", "tasks": tasks}, {"action": "answer", "text": "结束"}]
        )
        res = self.run_quick(fake)
        self.assertEqual(res.status, "done")
        self.assertEqual(fake.calls.count("subagent"), 20)
        sub_ds = [d for d in store.task_decisions(res.task_id) if d["dtype"] == "subagent"]
        self.assertEqual(len(sub_ds), 20)
        self.assertEqual(sub_ds[-1]["choice"], "角色19")
        self.assertIn("角色19的成果", fake.oct_users[-1])
        self.assertNotIn("截断", fake.oct_users[-1])
        self.assertIn("不设固定上限", fake.oct_users[0])

    def test_oct_continues_past_budget_reference_without_step_cap(self):
        fake = FakeComplete(
            [
                {"action": "spawn_swarm", "tasks": [{"name": "循环", "task": "继续"}]},
                {"action": "spawn_swarm", "tasks": [{"name": "循环", "task": "继续"}]},
                {"action": "spawn_swarm", "tasks": [{"name": "循环", "task": "继续"}]},
                {"action": "answer", "text": "按需完成"},
            ]
        )
        res = self.run_quick(fake, budget_tokens=80)
        self.assertEqual(res.status, "done")
        self.assertEqual(res.rounds, 4)
        self.assertEqual(res.budget_tokens, 80)
        self.assertEqual(store.get_task(res.task_id)["budget_tokens"], 80)
        self.assertIsNone(store.get_task(res.task_id)["pause_kind"])
        self.assertIn("倾向建议", fake.oct_users[0])
        self.assertIn("不构成硬上限", fake.oct_users[0])
        self.assertIn("已接近或超过参考预算", fake.oct_users[3])
        self.assertNotIn("已接近或超过参考预算", fake.oct_users[0])
        self.assertEqual([d for d in store.task_decisions(res.task_id) if d["dtype"] == "budget"], [])

    def test_subagent_invalid_tier_falls_back(self):
        fake = FakeComplete(
            [
                {
                    "action": "spawn_swarm",
                    "tasks": [
                        {"name": "甲", "task": "a", "tier": "strong"},
                        {"name": "乙", "task": "b", "tier": "super"},
                    ],
                },
                {"action": "answer", "text": "结束"},
            ]
        )
        self.run_quick(fake)
        self.assertEqual(fake.subagent_tiers, ["strong", self.roles["subagent"]["tier"]])

    def _spawn_eval_deliver(self, score):
        def do_eval(msg):
            return {"action": "evaluate", "assets": [_asset_ids(msg)[0]]}

        def do_deliver(msg):
            return {"action": "deliver", "asset_id": _asset_ids(msg)[0]}

        return FakeComplete(
            [
                {"action": "spawn_swarm", "tasks": [{"name": "草稿", "task": "写回答"}]},
                do_eval,
                do_deliver,
            ],
            judge_scores=[score],
        )

    def test_evaluate_then_deliver_verified(self):
        fake = self._spawn_eval_deliver(8.5)
        res = self.run_quick(fake)
        self.assertEqual(res.status, "done")
        self.assertAlmostEqual(res.final_score, 8.5)
        self.assertEqual(store.get_asset(res.artifact_asset_id)["state"], "已校验")
        self.assertEqual(fake.calls, ["oct", "subagent", "oct", "judge", "oct"])
        evals = store.task_evals(res.task_id)
        self.assertEqual(len(evals), 1)
        self.assertEqual(evals[0]["round"], 2)
        self.assertEqual(evals[0]["dimension"], "需求对齐")
        self.assertIn("执行记录（系统生成）", fake.judge_users[0])
        self.assertIn("任务进展（系统记录）", fake.judge_users[0])
        self.assertIn("子 agent", fake.judge_users[0])
        self.assertIn("已有评分", fake.oct_users[-1])
        self.assertIn("8.50", fake.oct_users[-1])

    def test_evaluator_sees_user_reply_and_progress(self):
        def eval_plan(msg):
            return {"action": "evaluate", "assets": [_asset_ids(msg)[0]]}

        fake = FakeComplete(
            [
                {"action": "propose_plan", "plan": "先方案后代码"},
                eval_plan,
                {"action": "answer", "text": "完成"},
            ],
            judge_scores=[8.0],
        )
        res = self.run_quick(fake)
        self.assertEqual(res.status, "waiting")
        res2 = self.resume(res.task_id, "方向确认，可以执行", fake)
        self.assertEqual(res2.status, "done")
        judge_prompt = fake.judge_users[0]
        self.assertIn("方向确认，可以执行", judge_prompt)
        self.assertIn("propose_plan", judge_prompt)
        self.assertIn("任务进展（系统记录）", judge_prompt)

    def test_evaluate_below_pass_is_generated(self):
        fake = self._spawn_eval_deliver(6.0)
        res = self.run_quick(fake)
        self.assertAlmostEqual(res.final_score, 6.0)
        self.assertEqual(store.get_asset(res.artifact_asset_id)["state"], "已生成")

    def test_standard_dial_uses_two_evaluators(self):
        def do_eval(msg):
            return {"action": "evaluate", "assets": [_asset_ids(msg)[0]]}

        def do_deliver(msg):
            return {"action": "deliver", "asset_id": _asset_ids(msg)[0]}

        fake = FakeComplete(
            [
                {"action": "spawn_swarm", "tasks": [{"name": "草稿", "task": "写回答"}]},
                do_eval,
                do_deliver,
            ],
            judge_scores=[8.0, 9.0],
        )
        res = self.run_task(fake, dial="standard")
        self.assertEqual(fake.calls.count("judge"), 2)
        self.assertEqual(len(store.task_evals(res.task_id)), 2)
        self.assertAlmostEqual(res.final_score, (8.0 * 0.5 + 9.0 * 0.3) / 0.8)
        self.assertEqual(store.get_asset(res.artifact_asset_id)["state"], "已校验")

    def test_dial_is_preference_and_evaluate_can_override(self):
        def do_eval(msg):
            return {"action": "evaluate", "assets": [_asset_ids(msg)[0]], "evaluators": 1}

        def do_deliver(msg):
            return {"action": "deliver", "asset_id": _asset_ids(msg)[0]}

        fake = FakeComplete(
            [
                {"action": "spawn_swarm", "tasks": [{"name": "草稿", "task": "写回答"}]},
                do_eval,
                do_deliver,
            ],
            judge_scores=[8.0],
        )
        res = self.run_task(fake, dial="standard")
        self.assertEqual(res.status, "done")
        self.assertEqual(fake.calls.count("judge"), 1)
        self.assertEqual([e["dimension"] for e in store.task_evals(res.task_id)], ["需求对齐"])
        self.assertIn("建议 evaluate 约 2 个评审维度", fake.oct_users[0])
        self.assertIn("按需增减", fake.oct_users[0])

    def test_evaluate_unknown_assets_skipped(self):
        fake = FakeComplete(
            [
                {"action": "evaluate", "assets": ["a_ffffffffff"]},
                {"action": "answer", "text": "完成"},
            ]
        )
        res = self.run_quick(fake)
        self.assertEqual(res.status, "done")
        self.assertEqual(fake.calls.count("judge"), 0)
        ds = store.task_decisions(res.task_id)
        ev = [d for d in ds if d["dtype"] == "evaluate"]
        self.assertEqual(ev[0]["choice"], "skipped")

    def test_deliver_prefers_asset_over_commentary_text(self):
        def do_eval(msg):
            return {"action": "evaluate", "assets": [_asset_ids(msg)[0]]}

        def do_deliver(msg):
            return {
                "action": "deliver",
                "asset_id": _asset_ids(msg)[0],
                "text": "成品见交付素材，详见上文。",
            }

        fake = FakeComplete(
            [
                {"action": "spawn_swarm", "tasks": [{"name": "正文", "task": "写长文"}]},
                do_eval,
                do_deliver,
            ],
            subagent_reply="这是完整正文内容",
            judge_scores=[8.5],
        )
        res = self.run_quick(fake)
        self.assertEqual(res.status, "done")
        self.assertEqual(res.artifact_text, "这是完整正文内容")
        self.assertEqual(store.get_asset(res.artifact_asset_id)["state"], "已校验")
        self.assertAlmostEqual(res.final_score, 8.5)

    def test_deliver_without_assets_retries(self):
        fake = FakeComplete([{"action": "deliver"}, {"action": "answer", "text": "兜底回答"}])
        res = self.run_quick(fake)
        self.assertEqual(res.status, "done")
        self.assertEqual(res.rounds, 2)
        self.assertEqual(res.artifact_text, "兜底回答")
        self.assertIn("deliver 无可用素材", fake.oct_users[1])

    def test_ask_user_then_reply(self):
        fake = FakeComplete(
            [
                {"action": "ask_user", "question": "要中文还是英文？"},
                {"action": "answer", "text": "中文回答"},
            ]
        )
        res = self.run_quick(fake)
        self.assertEqual(res.status, "waiting")
        self.assertEqual(res.question, "要中文还是英文？")
        res2 = self.resume(res.task_id, "用中文", fake)
        self.assertEqual(res2.status, "done")
        self.assertEqual(res2.rounds, 2)
        self.assertIn("用中文", fake.oct_users[-1])

    def test_parse_fail_then_recover(self):
        fake = FakeComplete(["不是 JSON", {"action": "answer", "text": "恢复成功"}])
        res = self.run_quick(fake)
        self.assertEqual(res.status, "done")
        self.assertEqual(res.rounds, 2)
        self.assertEqual(res.artifact_text, "恢复成功")
        self.assertIn("上次输出解析失败", fake.oct_users[-1])
        dtypes = [d["dtype"] for d in store.task_decisions(res.task_id)]
        self.assertIn("oct", dtypes)
        choices = [d["choice"] for d in store.task_decisions(res.task_id) if d["dtype"] == "oct"]
        self.assertEqual(choices, ["parse_fail", "answer"])

    def test_continue_done_task_keeps_context_and_rebuilds_without_checkpoint(self):
        fake = FakeComplete([{"action": "answer", "text": "第一版结论：先做绿化普查"}])
        res = self.run_task(fake, requirement="写城市绿化方案")
        self.assertEqual(res.status, "done")
        ck = json.loads(store.get_task(res.task_id)["checkpoint"] or "{}")
        self.assertTrue(ck.get("artifacts"))
        self.assertEqual(ck.get("budget", {}).get("spent_tokens"), 15)

        fake2 = FakeComplete([{"action": "answer", "text": "第二版：补充养护预算"}])
        res2 = orchestrator.continue_task(
            res.task_id, "继续任务", registry=REG, policy=self.policy, roles=self.roles,
            complete=fake2, async_sidecar=False,
        )
        self.assertEqual(res2.task_id, res.task_id)
        self.assertEqual(res2.status, "done")
        self.assertEqual(res2.rounds, 2)
        prompt = fake2.oct_users[0]
        self.assertIn("写城市绿化方案", prompt)
        self.assertIn("第一版结论", prompt)
        self.assertIn("继续任务", prompt)
        self.assertIn("任务完成后追加", prompt)
        self.assertIn("沿用本任务已有素材", prompt)
        decs = store.task_decisions(res.task_id)
        self.assertTrue(any(d["dtype"] == "user_answer" and d["choice"] == "continue" for d in decs))
        self.assertEqual(store.get_task(res.task_id)["status"], "done")

        with store._db() as conn:
            conn.execute("UPDATE tasks SET checkpoint='' WHERE id=?", (res.task_id,))
        fake3 = FakeComplete([{"action": "answer", "text": "第三版：旧任务无断点也能继续"}])
        res3 = orchestrator.continue_task(
            res.task_id, "再补风险清单", registry=REG, policy=self.policy, roles=self.roles,
            complete=fake3, async_sidecar=False,
        )
        self.assertEqual(res3.status, "done")
        self.assertIn("写城市绿化方案", fake3.oct_users[0])
        self.assertIn("第二版", fake3.oct_users[0])

    def test_continue_rejects_waiting_or_unknown_task(self):
        fake = FakeComplete([{"action": "ask_user", "question": "要中文还是英文？"}])
        res = self.run_task(fake)
        self.assertEqual(res.status, "waiting")
        with self.assertRaises(cfg.ConfigError):
            orchestrator.continue_task(
                res.task_id, "继续", registry=REG, policy=self.policy, roles=self.roles,
                complete=fake, async_sidecar=False,
            )
        with self.assertRaises(cfg.ConfigError):
            orchestrator.continue_task(
                "t_missing", "继续", registry=REG, policy=self.policy, roles=self.roles,
                complete=fake, async_sidecar=False,
            )

    def test_parse_fail_twice_delivers_existing_artifact(self):
        fake = FakeComplete(
            [
                {"action": "spawn_swarm", "tasks": [{"name": "草稿", "task": "写回答"}]},
                "不是 JSON",
                "还不是 JSON",
            ],
            subagent_reply="已有成果文本",
        )
        res = self.run_quick(fake)
        self.assertEqual(res.status, "done")
        self.assertEqual(res.rounds, 3)
        self.assertEqual(res.artifact_text, "已有成果文本")
        emit = [d for d in store.task_decisions(res.task_id) if d["dtype"] == "emit"][0]
        self.assertIn("连续解析失败", emit["reason"])

    def test_parse_fail_twice_without_artifact_fails(self):
        fake = FakeComplete(["不是 JSON", "也不是 JSON"])
        with self.assertRaises(RuntimeError):
            self.run_quick(fake)
        task = store.list_tasks(1)[0]
        self.assertEqual(task["status"], "failed")
        self.assertIn("连续无法解析", task["error"])

    def test_budget_reference_soft_and_resume_doubles(self):
        fake = FakeComplete(
            [
                {"action": "spawn_swarm", "tasks": [{"name": "甲", "task": "干活"}]},
                {"action": "ask_user", "question": "已超出参考预算，是否继续？"},
                {"action": "answer", "text": "预算内完成"},
            ]
        )
        res = self.run_quick(fake, budget_tokens=10)
        # 预算只作参考，不再强制暂停；oct 可自行决定提问或继续
        self.assertEqual(res.status, "waiting")
        self.assertEqual(res.question, "已超出参考预算，是否继续？")
        self.assertEqual(res.budget_tokens, 10)
        task = store.get_task(res.task_id)
        self.assertEqual(task["status"], "waiting")
        self.assertEqual(task["pause_kind"], "ask_user")
        self.assertEqual(task["rounds"], 2)
        self.assertEqual(fake.calls.count("subagent"), 1)

        res2 = self.resume(res.task_id, "继续，写简洁点", fake)
        self.assertEqual(res2.status, "done")
        self.assertEqual(res2.rounds, 3)
        self.assertEqual(res2.artifact_text, "预算内完成")
        t2 = store.get_task(res.task_id)
        self.assertEqual(t2["status"], "done")
        self.assertEqual(t2["budget_tokens"], 20)
        ds = store.task_decisions(res.task_id)
        budget_ds = [d for d in ds if d["dtype"] == "budget"]
        self.assertEqual(budget_ds[0]["choice"], "10 -> 20")
        self.assertIn("继续，写简洁点", fake.oct_users[-1])

    def test_resume_empty_rejected_and_stop_without_artifact(self):
        fake = FakeComplete([{"action": "propose_plan", "plan": "计划文本"}])
        res = self.run_quick(fake)
        self.assertEqual(res.status, "waiting")
        with self.assertRaises(cfg.ConfigError):
            self.resume(res.task_id, "   ", fake)
        self.assertEqual(store.get_task(res.task_id)["status"], "waiting")
        res2 = self.resume(res.task_id, "停止", fake)
        self.assertEqual(res2.status, "done")
        self.assertIsNone(res2.artifact_asset_id)
        self.assertEqual(store.get_task(res.task_id)["status"], "done")
        choices = [(d["dtype"], d["choice"]) for d in store.task_decisions(res.task_id)]
        self.assertIn(("user_answer", "stop"), choices)

    def test_resume_stop_delivers_existing_best(self):
        fake = FakeComplete(
            [
                {"action": "spawn_swarm", "tasks": [{"name": "草稿", "task": "写回答"}]},
                {"action": "ask_user", "question": "继续吗？"},
            ]
        )
        res = self.run_quick(fake)
        self.assertEqual(res.status, "waiting")
        res2 = self.resume(res.task_id, "停止", fake)
        self.assertEqual(res2.status, "done")
        self.assertEqual(res2.artifact_text, "草稿的成果")

    def test_resume_requires_waiting_task(self):
        fake = FakeComplete([{"action": "answer", "text": "完成"}])
        res = self.run_quick(fake)
        with self.assertRaises(cfg.ConfigError):
            self.resume(res.task_id, "继续", fake)

    def test_invalid_inputs(self):
        fake = FakeComplete([{"action": "answer", "text": "x"}])
        with self.assertRaises(cfg.ConfigError):
            self.run_task(fake, dispatch="nope")
        with self.assertRaises(cfg.ConfigError):
            self.run_task(fake, dial="nope")
        with self.assertRaises(cfg.ConfigError):
            self.run_task(fake, requirement="  ")


class TestPatterns(Base):
    def test_save_version_list_and_get(self):
        store.init_db()
        p1 = store.save_pattern("审稿型", "先列提纲，再成文，末尾列风险清单", "审稿场景")
        self.assertTrue(p1["id"].startswith("p_"))
        self.assertEqual((p1["name"], p1["version"], p1["hits"]), ("审稿型", 1, 0))
        p2 = store.save_pattern("审稿型", "先列提纲，再成文，末尾列风险清单与依据", "")
        self.assertEqual(p2["id"], p1["id"])
        self.assertEqual(p2["version"], 2)
        self.assertEqual(p2["summary"], "审稿场景")
        self.assertEqual(store.get_pattern("审稿型")["body"], "先列提纲，再成文，末尾列风险清单与依据")
        self.assertEqual(store.get_pattern(p2["id"])["name"], "审稿型")
        store.save_pattern("数据优先", "每个结论给数字依据", "数据")
        self.assertEqual({x["name"] for x in store.list_patterns()}, {"数据优先", "审稿型"})
        store.bump_pattern_hit(p2["id"])
        self.assertEqual(store.get_pattern(p2["id"])["hits"], 1)
        with self.assertRaises(ValueError):
            store.save_pattern("  ", "x")
        with self.assertRaises(ValueError):
            store.save_pattern("空体", "  ")

    def test_user_specified_pattern_injected(self):
        store.init_db()
        store.save_pattern("审稿型", "先列提纲，再成文，末尾列风险清单", "审稿场景")
        fake = FakeComplete([{"action": "answer", "text": "按审稿型完成"}])
        res = self.run_quick(fake, pattern="审稿型")
        self.assertEqual(res.status, "done")
        prompt = fake.oct_users[0]
        self.assertIn("当前 pattern", prompt)
        self.assertIn("审稿型 v1", prompt)
        self.assertIn("末尾列风险清单", prompt)
        self.assertNotIn("可用 pattern", prompt)
        task = store.get_task(res.task_id)
        self.assertEqual(task["pattern"], "审稿型")
        route = store.task_decisions(res.task_id)[0]
        self.assertEqual(route["detail"]["pattern"], "审稿型")
        self.assertIn("审稿型", route["reason"])

    def test_unknown_pattern_rejected(self):
        store.init_db()
        store.save_pattern("数据优先", "每个结论给数字依据")
        fake = FakeComplete([{"action": "answer", "text": "x"}])
        with self.assertRaises(cfg.ConfigError):
            self.run_quick(fake, pattern="不存在")
        self.assertEqual(store.list_tasks(), [])

    def test_oct_selects_pattern_and_lists_available(self):
        store.init_db()
        p = store.save_pattern("数据优先", "每个结论给数字依据与来源", "数据支撑")
        fake = FakeComplete(
            [
                {"action": "use_pattern", "pattern": "数据优先", "reason": "需求偏数据"},
                {"action": "answer", "text": "完成"},
            ]
        )
        res = self.run_quick(fake)
        self.assertEqual(res.status, "done")
        self.assertEqual(res.rounds, 2)
        first = fake.oct_users[0]
        self.assertIn("可用 pattern", first)
        self.assertIn("数据优先", first)
        self.assertIn("数据支撑", first)
        self.assertNotIn("当前 pattern", first)
        second = fake.oct_users[1]
        self.assertIn("当前 pattern", second)
        self.assertIn("数据优先 v1", second)
        self.assertIn("每个结论给数字依据与来源", second)
        self.assertEqual(store.get_pattern(p["id"])["hits"], 1)
        ds = [(d["dtype"], d["choice"]) for d in store.task_decisions(res.task_id)]
        self.assertIn(("use_pattern", "数据优先"), ds)
        self.assertIn(("oct", "use_pattern"), ds)
        self.assertEqual(store.get_task(res.task_id)["pattern"], "")

    def test_oct_unknown_pattern_skipped(self):
        store.init_db()
        store.save_pattern("数据优先", "每个结论给数字依据")
        fake = FakeComplete(
            [
                {"action": "use_pattern", "pattern": "不存在的模式"},
                {"action": "answer", "text": "仍可作答"},
            ]
        )
        res = self.run_quick(fake)
        self.assertEqual(res.status, "done")
        self.assertEqual(res.rounds, 2)
        self.assertIn("可用 pattern", fake.oct_users[1])
        ds = [(d["dtype"], d["choice"]) for d in store.task_decisions(res.task_id)]
        self.assertIn(("use_pattern", "skipped"), ds)


    def test_pattern_revise_bumps_version(self):
        store.init_db()
        self.assertIsNone(store.get_pattern("数据优先"))
        first = store.save_pattern("数据优先", "第一版正文", "摘要")
        self.assertEqual(first["version"], 1)
        revised = store.save_pattern("数据优先", "修订后的正文", "新摘要")
        self.assertEqual(revised["version"], 2)
        self.assertEqual(store.get_pattern("数据优先")["body"], "修订后的正文")
        self.assertEqual(len(store.list_patterns()), 1)

    def test_overview_counts(self):
        store.init_db()
        store.save_pattern("数据优先", "给数字依据", "数字支撑")
        p = store.get_pattern("数据优先")
        store.bump_pattern_hit(p["id"])
        store.add_memory("t_x", "case", "选方向", question="选哪个方向？", options=["A", "B"], chosen="A")
        store.add_memory("t_x", "mute", "别再问方向")
        fake = FakeComplete([{"action": "answer", "text": "直接回答"}])
        self.run_quick(fake)
        stats = store.overview()
        self.assertEqual(stats["tasks"], 1)
        self.assertEqual(stats["done"], 1)
        self.assertEqual(stats["assets_final"], 1)
        self.assertEqual(stats["patterns"], 1)
        self.assertEqual(stats["pattern_hits"], 1)
        self.assertEqual(stats["memory"], 2)
        self.assertEqual(stats["memory_cases"], 1)
        self.assertEqual(stats["memory_mutes"], 1)
        self.assertGreaterEqual(stats["assets"], 2)
        self.assertIn("已生成", stats["asset_states"])


class TestAskOptionsAndMemory(Base):
    def test_ask_user_with_options_pauses_and_records_case(self):
        fake = FakeComplete(
            [
                {
                    "action": "ask_user",
                    "question": "短剧用哪家视频 API？",
                    "options": ["A 家（便宜）", "B 家（效果好）", "沿用上次：A 家"],
                    "recommended": "沿用上次：A 家",
                    "reason": "需要定供应商",
                },
                {"action": "deliver", "text": "按 B 家出片"},
            ]
        )
        res = self.run_quick(fake)
        self.assertEqual(res.status, "waiting")
        t = store.get_task(res.task_id)
        self.assertEqual(t["pause_kind"], "ask_user")
        self.assertEqual(json.loads(t["options"]), ["A 家（便宜）", "B 家（效果好）", "沿用上次：A 家"])
        self.assertEqual(t["recommended"], "沿用上次：A 家")
        ask_dec = [d for d in store.task_decisions(res.task_id) if d["dtype"] == "ask_user"][-1]
        self.assertEqual(ask_dec["detail"]["options"][0], "A 家（便宜）")
        self.assertEqual(ask_dec["detail"]["recommended"], "沿用上次：A 家")
        self.assertEqual(store.list_memory(), [])

        r2 = self.resume(res.task_id, "B 家（效果好）", fake)
        self.assertEqual(r2.status, "done")
        self.assertIn("用户选：B 家（效果好）", fake.oct_users[-1])
        mem = store.list_memory()
        self.assertEqual(len(mem), 1)
        self.assertEqual(mem[0]["kind"], "case")
        self.assertEqual(mem[0]["task_id"], res.task_id)
        self.assertEqual(mem[0]["chosen"], "B 家（效果好）")
        self.assertEqual(mem[0]["options"], ["A 家（便宜）", "B 家（效果好）", "沿用上次：A 家"])
        # 清空后任务不再挂选项
        t2 = store.get_task(res.task_id)
        self.assertEqual((t2["options"], t2["recommended"], t2["question"]), ("[]", "", None))

    def test_mute_statement_recorded_and_injected_to_next_task(self):
        fake = FakeComplete(
            [
                {
                    "action": "ask_user",
                    "question": "短剧用哪家视频 API？",
                    "options": ["A 家", "B 家"],
                    "recommended": "A 家",
                },
                {"action": "deliver", "text": "按 A 家出片"},
            ]
        )
        res = self.run_quick(fake)
        self.assertEqual(res.status, "waiting")
        r2 = self.resume(res.task_id, "这类以后别再问我，按你判断来", fake)
        self.assertEqual(r2.status, "done")
        rows = store.list_memory()
        self.assertEqual([m["kind"] for m in rows], ["mute", "case"])
        self.assertIn("短剧用哪家视频 API", rows[0]["about"])

        fake2 = FakeComplete([{"action": "answer", "text": "直接回答"}])
        res2 = self.run_quick(fake2, requirement="再写一段说明")
        self.assertEqual(res2.status, "done")
        prompt = fake2.oct_users[0]
        self.assertIn("主记忆", prompt)
        self.assertIn("用户明确要求不再询问的类别（遇到同类情形直接按你的判断执行，不要提问）", prompt)
        self.assertIn("这类以后别再问我，按你判断来", prompt)
        self.assertIn("此前询问判例", prompt)

    def test_no_memory_written_for_direct_answer(self):
        fake = FakeComplete([{"action": "answer", "text": "直接回答"}])
        res = self.run_quick(fake)
        self.assertEqual(res.status, "done")
        self.assertEqual(store.list_memory(), [])
        self.assertIn("用户明确要求不再询问的类别：无", fake.oct_users[0])
        self.assertIn("此前询问判例：无", fake.oct_users[0])

    def test_recent_memory_orders_newest_first(self):
        store.init_db()
        store.add_memory("t1", "case", "a1", question="q1", chosen="c1")
        store.add_memory("t1", "case", "a2", question="q2", chosen="c2")
        store.add_memory("t2", "mute", "m1")
        mem = store.recent_memory(limit=8)
        self.assertEqual([c["chosen"] for c in mem["cases"]], ["c2", "c1"])
        self.assertEqual([m["about"] for m in mem["mutes"]], ["m1"])
        self.assertEqual(len(store.list_memory(kind="case")), 2)
        self.assertEqual(store.list_memory(limit=1)[0]["kind"], "mute")


if __name__ == "__main__":
    unittest.main()
