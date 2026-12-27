"""P5 模型池离线测试：档位元数据、媒体名录、oct 上下文注入、按任务选档、规划模型与回退。"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from omni import auth, canvas, capabilities as C, config as cfg, graph_tools, kernel, orchestrator, providers, store

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import register_media_components as R  # noqa: E402


def models_payload() -> dict:
    return {
        "providers": {
            "dashscope": {
                "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                "api_key_env": "DASHSCOPE_API_KEY",
            },
            "fake": {"base_url": "http://127.0.0.1:1", "api_key_env": ""},
            "other": {"base_url": "http://127.0.0.1:1", "api_key_env": "OTHER_API_KEY"},
        },
        "tiers": {
            "astra": {
                "provider": "fake",
                "model": "gpt-6.3-astra",
                "label": "主脑档",
                "description": "主循环",
                "tags": ["编排", "推理"],
                "cost": 5,
            },
            "kimi": {
                "provider": "fake",
                "model": "kimi-k3.2-flash",
                "label": "Kimi 规划",
                "description": "规划快",
                "tags": ["规划", "长文"],
                "cost": 2,
            },
            "deepseek": {
                "provider": "other",
                "model": "deepseek-v4.1-flash",
                "description": "执行与代码",
                "tags": ["执行"],
            },
            "strong": {"provider": "fake", "model": "m-strong"},
            "mid": {"provider": "fake", "model": "m-mid"},
            "weak": {"provider": "fake", "model": "m-weak"},
        },
        "media": {
            "video": [
                {
                    "name": "happywan",
                    "provider": "other",
                    "model": "happywan-1.0",
                    "description": "高质量视频",
                    "cost": 2,
                },
                {"name": "wan2.2-i2v-flash", "provider": "fake", "model": "wan2.2-i2v-flash"},
            ],
            "image": [{"name": "qwen-image-2.0", "provider": "fake"}],
            "audio": [
                {"name": "qwen3-tts-flash", "provider": "fake", "capability": "my_tts"}
            ],
        },
    }


class FakeComplete:
    """按系统提示路由；记录每次调用的 tier/角色；可按档位模拟失败。"""

    def __init__(self, actions=None, *, fail_tiers=None, planner_reply="PLANNER_PLAN", planner_empty=False):
        self.actions = list(actions or [])
        self.fail_tiers = set(fail_tiers or [])
        self.planner_reply = planner_reply
        self.planner_empty = planner_empty
        self.i = 0
        self.calls: list[dict] = []
        self.oct_users: list[str] = []
        self.planner_users: list[str] = []

    def __call__(self, registry, tier, messages, temperature=0.7, **kw):
        system = messages[0]["content"] if messages else ""
        user = messages[1]["content"] if len(messages) > 1 else ""
        if "orchestrator（oct）" in system:
            role = "oct"
            self.oct_users.append(user)
            a = (
                self.actions[min(self.i, len(self.actions) - 1)]
                if self.actions
                else {"action": "answer", "text": "完成"}
            )
            self.i += 1
            if callable(a):
                a = a(user)
            text = a if isinstance(a, str) else json.dumps(a, ensure_ascii=False)
        elif "规划者（planner）" in system:
            role = "planner"
            self.planner_users.append(user)
            text = "" if self.planner_empty else self.planner_reply
        elif "独立评审" in system:
            role = "evaluator"
            text = '{"score": 8.0, "reason": "符合"}'
        elif "压缩器" in system:
            role = "compressor"
            text = "摘要"
        elif "子 agent" in system:
            role = "subagent"
            text = f"{tier} 成果"
        elif "能力生成器" in system:
            role = "evolve"
            text = "{}"
        else:
            role = "other"
            text = "其他"
        self.calls.append({"role": role, "tier": tier, "model": f"fake/{tier}"})
        if role in ("planner", "subagent") and tier in self.fail_tiers:
            raise providers.ProviderError(f"未配置 API Key：{tier}")
        return providers.ChatResult(
            text=text, model=f"fake/{tier}", prompt_tokens=10, completion_tokens=5, latency_ms=1
        )


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omni_p5_"))
        self._old = (cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR, cfg.CONFIG_DIR, cfg.WORKSPACE_DIR)
        self._old_env = {k: os.environ.pop(k, None) for k in ("DASHSCOPE_API_KEY", "OTHER_API_KEY")}
        cfg.DATA_DIR = self.tmp / "data"
        cfg.DB_PATH = cfg.DATA_DIR / "omni.db"
        cfg.BLOB_DIR = cfg.DATA_DIR / "blobs"
        cfg.WORKSPACE_DIR = cfg.DATA_DIR / "workspace"
        cfg.CONFIG_DIR = self.tmp / "config"
        (cfg.CONFIG_DIR / "contracts").mkdir(parents=True, exist_ok=True)
        (cfg.CONFIG_DIR / "templates").mkdir(parents=True, exist_ok=True)
        for name in ("policy.json", "roles.json"):
            shutil.copy(ROOT / "config" / name, cfg.CONFIG_DIR / name)
        for sub in ("contracts", "templates"):
            for p in sorted((ROOT / "config" / sub).glob("*.json")):
                shutil.copy(p, cfg.CONFIG_DIR / sub / p.name)
        (cfg.CONFIG_DIR / "models.json").write_text(
            json.dumps(models_payload(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.policy = cfg.load_policy()
        self.roles = cfg.load_roles()
        self.roles["oct"]["tier"] = "astra"
        self.roles["subagent"]["tier"] = "mid"
        self.roles["compressor"]["tier"] = "weak"
        store.init_db()
        self.uid = auth.create_user("alice", "password12")["id"]
        self.uid2 = auth.create_user("bob", "password12")["id"]
        auth.add_api_key(self.uid, "fake", "sk-fake-alice")
        for name, (summary, spec) in R.build_specs(base_url="http://127.0.0.1:1", ffmpeg="ffmpeg").items():
            if name in ("dashscope_t2i", "dashscope_i2v"):
                C.save_capability("component", name, spec=spec, summary=summary)
        C.save_capability(
            "component",
            "text_prompt",
            spec={
                "type": "prompt",
                "template": "标题：{{topic}}",
                "inputs": {"topic": {"required": True}},
            },
            summary="简单提示词组件",
        )
        self.registry = cfg.load_registry(user_id=self.uid)

    def tearDown(self):
        for k, v in zip(("DATA_DIR", "DB_PATH", "BLOB_DIR", "CONFIG_DIR", "WORKSPACE_DIR"), self._old):
            setattr(cfg, k, v)
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_oct(self, actions, requirement="写一段说明", dial="quick", **fake_kw):
        fake = FakeComplete(actions, **fake_kw)
        res = orchestrator.run(
            requirement,
            dial,
            registry=self.registry,
            policy=self.policy,
            roles=self.roles,
            complete=fake,
            async_sidecar=False,
            user_id=self.uid,
        )
        return res, fake


class TestModelPoolConfig(Base):
    def test_registry_metadata_media_and_provider_info(self):
        reg = self.registry
        kimi = reg.spec("kimi")
        self.assertEqual(kimi.label, "Kimi 规划")
        self.assertEqual(kimi.description, "规划快")
        self.assertEqual(kimi.tags, ("规划", "长文"))
        self.assertEqual(kimi.cost, 2.0)
        self.assertEqual(reg.spec("astra").ref, "fake/gpt-6.3-astra")
        self.assertIsNone(reg.spec("deepseek").cost)

        by_name = {m["name"]: m for m in reg.media}
        self.assertEqual(set(by_name), {"happywan", "wan2.2-i2v-flash", "qwen-image-2.0", "qwen3-tts-flash"})
        self.assertEqual(by_name["happywan"]["modality"], "video")
        self.assertEqual(by_name["happywan"]["provider"], "other")
        self.assertEqual(by_name["happywan"]["model"], "happywan-1.0")
        self.assertEqual(by_name["qwen-image-2.0"]["model"], "qwen-image-2.0")
        self.assertEqual(by_name["qwen3-tts-flash"]["capability"], "my_tts")

        # 可用性按当前用户 Key 判定：alice 只有 fake；bob 没有任何 Key
        tiers = {t["tier"]: t for t in cfg.tier_catalog(reg, user_id=self.uid)}
        self.assertTrue(tiers["astra"]["available"])
        self.assertTrue(tiers["kimi"]["available"])
        self.assertFalse(tiers["deepseek"]["available"])
        self.assertEqual(tiers["kimi"]["tags"], ["规划", "长文"])
        media = {m["name"]: m for m in cfg.media_catalog(reg, user_id=self.uid)}
        self.assertFalse(media["happywan"]["available"])
        self.assertTrue(media["wan2.2-i2v-flash"]["available"])
        self.assertTrue(all(not t["available"] for t in cfg.tier_catalog(reg, user_id=self.uid2)))

        # 给 alice 加 other Key 后立即可用（无需重建 registry）
        auth.add_api_key(self.uid, "other", "sk-other-alice")
        tiers = {t["tier"]: t for t in cfg.tier_catalog(reg, user_id=self.uid)}
        self.assertTrue(tiers["deepseek"]["available"])
        media = {m["name"]: m for m in cfg.media_catalog(reg, user_id=self.uid)}
        self.assertTrue(media["happywan"]["available"])

        # 配置页的 provider 列表同时汇总 LLM 档位与媒体模型名
        info = {p["name"]: p for p in cfg.list_provider_info(cfg.CONFIG_DIR / "models.json")}
        self.assertIn("gpt-6.3-astra", info["fake"]["models"])
        self.assertIn("kimi-k3.2-flash", info["fake"]["models"])
        self.assertIn("qwen-image-2.0", info["fake"]["models"])
        self.assertIn("deepseek-v4.1-flash", info["other"]["models"])
        self.assertIn("happywan-1.0", info["other"]["models"])

        # 非法 media 条目（未知 provider / 缺名）被忽略，不拖垮整个配置
        bad = models_payload()
        bad["media"] = {
            "video": [
                {"name": "x", "provider": "nope"},
                {"provider": "fake"},
                {"name": "ok", "provider": "fake", "model": "ok-1"},
            ]
        }
        alt = self.tmp / "alt_models.json"
        alt.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
        reg2 = cfg.load_registry(alt, user_id=self.uid)
        self.assertEqual([(m["name"], m["model"]) for m in reg2.media], [("ok", "ok-1")])

    def test_provider_enable_thinking_flag(self):
        # DashScope 默认发送 enable_thinking；其它 OpenAI 兼容端点默认不发送，避免 400
        self.assertTrue(providers._send_enable_thinking("dashscope", {"base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1"}))
        self.assertTrue(
            providers._send_enable_thinking("intl", {"base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"})
        )
        self.assertFalse(providers._send_enable_thinking("other", {"base_url": "https://api.deepseek.com/v1"}))
        self.assertTrue(
            providers._send_enable_thinking("other", {"base_url": "https://x/v1", "send_enable_thinking": True})
        )
        self.assertFalse(
            providers._send_enable_thinking("dashscope", {"base_url": "", "send_enable_thinking": False})
        )

    def test_kernel_parses_plan_and_swarm_tier_and_prompt_doc(self):
        a = kernel.parse_action('{"action":"propose_plan","plan":"先调研","tier":"Kimi","reason":"r"}')
        self.assertIsNotNone(a)
        self.assertEqual(a.args["plan"], "先调研")
        self.assertEqual(a.args["tier"], "kimi")
        a2 = kernel.parse_action('{"action":"propose_plan","plan":"直接计划"}')
        self.assertEqual(a2.args, {"plan": "直接计划", "reason": ""})
        s = kernel.parse_action(
            '{"action":"spawn_swarm","tasks":[{"name":"n","task":"t","tier":"DeepSeek"},{"name":"m","task":"u"}]}'
        )
        self.assertEqual(s.args["tasks"][0]["tier"], "deepseek")
        self.assertNotIn("tier", s.args["tasks"][1])
        # 未知档位不在解析阶段拦截，由编排器回退
        s2 = kernel.parse_action('{"action":"spawn_swarm","tasks":[{"name":"n","task":"t","tier":"ghost"}]}')
        self.assertEqual(s2.args["tasks"][0]["tier"], "ghost")

        raw = json.loads((ROOT / "config" / "roles.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(int(raw["version"]), 12)
        sys_prompt = raw["roles"]["oct"]["system"]
        self.assertIn("可选模型档位", sys_prompt)
        self.assertIn("可选媒体模型", sys_prompt)
        self.assertIn("tier", sys_prompt)
        self.assertNotIn("strong|mid|weak", sys_prompt)


class TestOctSelection(Base):
    def test_oct_context_lists_tiers_and_media_with_availability(self):
        res, fake = self.run_oct([{"action": "answer", "text": "ok"}])
        self.assertEqual(res.status, "done")
        ctx = fake.oct_users[0]
        self.assertIn("可选模型档位", ctx)
        self.assertIn("spawn_swarm 子任务用 tier 选档", ctx)
        self.assertIn("propose_plan 用 tier 指定规划模型", ctx)
        self.assertIn("- astra ✅ | fake/gpt-6.3-astra | 主脑档 | 擅长：编排、推理 | 主循环 | 相对成本 5 | 主脑默认", ctx)
        self.assertIn("- kimi ✅ | fake/kimi-k3.2-flash | Kimi 规划 | 擅长：规划、长文 | 规划快 | 相对成本 2", ctx)
        self.assertIn("- deepseek ⚠️未配置Key | other/deepseek-v4.1-flash | 擅长：执行 | 执行与代码", ctx)
        self.assertIn("- mid ✅ | fake/m-mid | 子 agent 默认", ctx)
        self.assertIn("可选媒体模型", ctx)
        self.assertIn("- [video] happywan ⚠️未配置Key | model 参数填 happywan-1.0 | provider other | 组件 dashscope_i2v | 参考价 2 | 高质量视频", ctx)
        self.assertIn("- [video] wan2.2-i2v-flash ✅ | model 参数填 wan2.2-i2v-flash", ctx)
        self.assertIn("- [image] qwen-image-2.0 ✅ | model 参数填 qwen-image-2.0 | provider fake | 组件 dashscope_t2i", ctx)
        self.assertIn("- [audio] qwen3-tts-flash ✅ | model 参数填 qwen3-tts-flash | provider fake | 组件 my_tts", ctx)

        # 加上 other Key 后，下一轮上下文里对应档位/媒体模型变为可用
        auth.add_api_key(self.uid, "other", "sk-other-alice")
        res2, fake2 = self.run_oct([{"action": "answer", "text": "ok"}])
        ctx2 = fake2.oct_users[0]
        self.assertIn("- deepseek ✅ | other/deepseek-v4.1-flash", ctx2)
        self.assertIn("- [video] happywan ✅ | model 参数填 happywan-1.0", ctx2)

    def test_spawn_swarm_per_task_tier_and_ledger(self):
        auth.add_api_key(self.uid, "other", "sk-other-alice")
        actions = [
            {
                "action": "spawn_swarm",
                "tasks": [
                    {"name": "规划", "task": "拆解需求", "tier": "kimi"},
                    {"name": "执行", "task": "写代码", "tier": "deepseek"},
                    {"name": "默认", "task": "总结"},
                    {"name": "越界", "task": "未知档位", "tier": "ghost"},
                ],
                "reason": "按任务性质分模型",
            },
            {"action": "answer", "text": "完成"},
        ]
        res, fake = self.run_oct(actions, requirement="多模型派发测试")
        self.assertEqual(res.status, "done")
        sub_tiers = sorted(c["tier"] for c in fake.calls if c["role"] == "subagent")
        self.assertEqual(sub_tiers, ["deepseek", "kimi", "mid", "mid"])
        self.assertEqual([c["tier"] for c in fake.calls if c["role"] == "oct"], ["astra", "astra"])

        decisions = store.task_decisions(res.task_id)
        sub = {d["choice"]: d for d in decisions if d["dtype"] == "subagent"}
        self.assertEqual(sorted(sub), sorted(["规划", "执行", "默认", "越界"]))
        self.assertEqual(sub["规划"]["detail"]["tier"], "kimi")
        self.assertEqual(sub["规划"]["detail"]["model"], "fake/kimi")
        self.assertEqual(sub["执行"]["detail"]["tier"], "deepseek")
        self.assertEqual(sub["默认"]["detail"]["tier"], "mid")
        self.assertEqual(sub["越界"]["detail"]["tier"], "mid")

        sub_assets = [a for a in store.list_task_assets(res.task_id) if a["meta"].get("kind") == "subagent"]
        by_title = {a["meta"].get("title"): a for a in sub_assets}
        self.assertEqual(by_title["规划"]["meta"]["tier"], "kimi")
        self.assertEqual(by_title["规划"]["meta"]["model"], "fake/kimi")
        self.assertEqual(store.asset_text(by_title["执行"]["id"]), "deepseek 成果")

    def test_spawn_swarm_falls_back_when_tier_key_missing(self):
        actions = [
            {"action": "spawn_swarm", "tasks": [{"name": "规划", "task": "拆解需求", "tier": "kimi"}], "reason": "试错"},
            {"action": "answer", "text": "完成"},
        ]
        res, fake = self.run_oct(actions, requirement="回退测试", fail_tiers={"kimi"})
        self.assertEqual(res.status, "done")
        sub_calls = [c["tier"] for c in fake.calls if c["role"] == "subagent"]
        self.assertEqual(sub_calls, ["kimi", "mid"])
        decs = [d for d in store.task_decisions(res.task_id) if d["dtype"] == "subagent"]
        self.assertEqual(len(decs), 1)
        d = decs[0]["detail"]
        self.assertEqual(d["tier"], "mid")
        self.assertEqual(d["requested_tier"], "kimi")
        self.assertIn("回退默认档位 mid", d["fallback"])
        self.assertEqual(d["model"], "fake/mid")
        sub_assets = [
            a for a in store.list_task_assets(res.task_id) if a["meta"].get("kind") == "subagent"
        ]
        self.assertEqual(store.asset_text(sub_assets[0]["id"]), "mid 成果")

    def test_propose_plan_uses_selected_planner_tier(self):
        actions = [
            {
                "action": "propose_plan",
                "plan": "草稿：先调研再写作",
                "tier": "kimi",
                "reason": "规划交给 Kimi",
            }
        ]
        res, fake = self.run_oct(
            actions, requirement="写一份行业报告", planner_reply="KIMI 计划：1 调研 2 写作 3 评审"
        )
        self.assertEqual(res.status, "waiting")
        self.assertIn("计划确认：\nKIMI 计划：1 调研 2 写作 3 评审", res.question)
        self.assertEqual([c["tier"] for c in fake.calls if c["role"] == "oct"], ["astra"])
        planner_calls = [c for c in fake.calls if c["role"] == "planner"]
        self.assertEqual([c["tier"] for c in planner_calls], ["kimi"])
        self.assertIn("写一份行业报告", fake.planner_users[0])
        self.assertIn("草稿：先调研再写作", fake.planner_users[0])

        decs = store.task_decisions(res.task_id)
        plan_decs = [d for d in decs if d["dtype"] == "plan"]
        self.assertEqual(len(plan_decs), 1)
        self.assertEqual(plan_decs[0]["choice"], "kimi")
        self.assertEqual(plan_decs[0]["detail"]["tier"], "kimi")
        self.assertEqual(plan_decs[0]["detail"]["model"], "fake/kimi")
        self.assertEqual(plan_decs[0]["detail"]["draft_chars"], len("草稿：先调研再写作"))
        plan_assets = [
            a for a in store.list_task_assets(res.task_id) if a["meta"].get("kind") == "plan"
        ]
        self.assertEqual(len(plan_assets), 1)
        self.assertEqual(store.asset_text(plan_assets[0]["id"]), "KIMI 计划：1 调研 2 写作 3 评审")
        self.assertGreaterEqual(res.spent_tokens, 30)

    def test_propose_plan_tier_edge_cases(self):
        base_action = {"action": "propose_plan", "plan": "主脑计划X", "tier": "kimi", "reason": "r"}
        # 1) 未注册档位：忽略 tier，直接用主脑计划
        a = dict(base_action, tier="ghost")
        res, fake = self.run_oct([a], requirement="未知档位测试")
        self.assertEqual(res.status, "waiting")
        self.assertIn("主脑计划X", res.question)
        self.assertEqual([c for c in fake.calls if c["role"] == "planner"], [])
        pd = [d for d in store.task_decisions(res.task_id) if d["dtype"] == "plan"][0]
        self.assertFalse(pd["detail"]["ok"])
        self.assertIn("未注册档位", pd["reason"])
        # 2) 与主脑同档位：无需二次调用
        a = dict(base_action, tier="astra")
        res, fake = self.run_oct([a], requirement="同档位测试")
        self.assertIn("主脑计划X", res.question)
        self.assertEqual([c for c in fake.calls if c["role"] == "planner"], [])
        # 3) 规划模型报错：回退主脑计划，任务不中断
        res, fake = self.run_oct([base_action], requirement="规划失败测试", fail_tiers={"kimi"})
        self.assertEqual(res.status, "waiting")
        self.assertIn("主脑计划X", res.question)
        pd = [d for d in store.task_decisions(res.task_id) if d["dtype"] == "plan"][0]
        self.assertFalse(pd["detail"]["ok"])
        self.assertIn("失败回退主脑计划", pd["reason"])
        # 4) 规划模型输出为空：回退主脑计划
        res, fake = self.run_oct([base_action], requirement="规划空输出测试", planner_empty=True)
        self.assertIn("主脑计划X", res.question)
        pd = [d for d in store.task_decisions(res.task_id) if d["dtype"] == "plan"][0]
        self.assertFalse(pd["detail"]["ok"])
        self.assertIn("输出为空", pd["reason"])

    def test_call_action_ledger_records_media_model(self):
        actions = [
            {"action": "call", "name": "text_prompt", "args": {"topic": "模型台账", "model": "happywan-1.0"}},
            {"action": "answer", "text": "ok"},
        ]
        res, fake = self.run_oct(actions, requirement="调用台账测试")
        self.assertEqual(res.status, "done")
        calls = [d for d in store.task_decisions(res.task_id) if d["dtype"] == "call"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["detail"]["model"], "happywan-1.0")


class TestMediaModelCanvas(Base):
    def test_update_params_changes_media_model_and_diff(self):
        graph = {
            "schema": 1,
            "nodes": [
                {"id": "img1", "title": "出图", "capability": "dashscope_t2i", "params": {"prompt": "雨夜街头"}}
            ],
            "edges": [],
            "groups": [],
        }
        cv = canvas.new_canvas(self.uid, "媒体模型测试", graph)
        self.assertTrue(cv["validation"]["ok"], cv["validation"])
        cid = cv["id"]
        res = graph_tools.run_tool(
            "update_params",
            {"canvas": cid, "node": "img1", "params": {"model": "happywan-1.0"}},
            owner_id=self.uid,
            state={},
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["version"], 2)
        self.assertTrue(res["validation"]["ok"], res["validation"])
        cv2 = canvas.get_canvas(cid, self.uid)
        node = next(n for n in cv2["graph"]["nodes"] if n["id"] == "img1")
        self.assertEqual(node["params"]["model"], "happywan-1.0")
        diff = canvas.diff_versions(cid, self.uid, 1, 2)
        ch = diff["nodes"]["changed"][0]
        self.assertEqual(ch["id"], "img1")
        self.assertEqual(ch["changes"][0]["field"], "params.model")
        self.assertEqual(ch["changes"][0]["new"], "happywan-1.0")
        vers = canvas.versions(cid, self.uid)
        self.assertEqual(vers[0]["source"], "ai")
        self.assertIn("update_params", vers[0]["note"])


if __name__ == "__main__":
    unittest.main()
