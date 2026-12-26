"""能力注册表导入导出、pattern 导入导出与自我进化的单元测试（不联网）。"""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from omni import capabilities as C
from omni import config as cfg
from omni import evolve, kernel, orchestrator, providers, store, vcs
from omni.config import ModelSpec, Registry

REG = Registry(
    tiers={
        "strong": ModelSpec("strong", "fake", "m-strong"),
        "mid": ModelSpec("mid", "fake", "m-mid"),
        "weak": ModelSpec("weak", "fake", "m-weak"),
    },
    providers={"fake": {"base_url": "http://127.0.0.1:1", "api_key_env": ""}},
)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omni_caps_"))
        self._old = (cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR, cfg.ROOT)
        cfg.DATA_DIR = self.tmp / "data"
        cfg.DB_PATH = cfg.DATA_DIR / "t.db"
        cfg.BLOB_DIR = cfg.DATA_DIR / "blobs"
        store.init_db()

    def tearDown(self):
        cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR, cfg.ROOT = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestCapabilities(Base):
    def test_skill_md_roundtrip(self):
        md = (
            "---\nname: pdf-extract\ndescription: 提取 PDF 文本\nlicense: MIT\n"
            "allowed-tools: [Read, Bash]\n---\n\n# 步骤\n1. 读文件\n"
        )
        rep = C.import_text(md)
        self.assertEqual(rep["skills"]["imported"], 1)
        self.assertTrue(rep["ok"])
        cap = C.get_capability("skill", "pdf-extract")
        self.assertEqual(cap["spec"]["allowed_tools"], ["Read", "Bash"])
        self.assertEqual(cap["body"], "# 步骤\n1. 读文件")
        out = C.skill_to_markdown(cap)
        self.assertIn("allowed-tools: [Read, Bash]", out)
        self.assertIn("description: 提取 PDF 文本", out)
        cap2 = C.get_capability("skill", cap["id"])
        self.assertEqual(cap2["name"], "pdf-extract")

    def test_skill_validation_rejects_empty_desc_or_body(self):
        with self.assertRaises(ValueError):
            C.save_capability("skill", "x", spec={"description": ""}, body="abc")
        with self.assertRaises(ValueError):
            C.save_capability("skill", "x", spec={"description": "d"}, body="")
        with self.assertRaises(ValueError):
            C.save_capability("skill", "../evil", spec={"description": "d"}, body="b")
        c = C.save_capability("skill", "fallback", summary="用摘要作说明", body="步骤")
        self.assertEqual(c["spec"]["description"], "用摘要作说明")

    def test_mcp_import_export_standard_format(self):
        data = {
            "mcpServers": {
                "fs": {"command": "npx", "args": ["-y", "server-fs"], "env": {"ROOT": "/tmp"}},
                "web": {"type": "http", "url": "https://mcp.example/api", "headers": {"X-Key": "k"}},
                "events": {"type": "sse", "url": "https://mcp.example/sse"},
            }
        }
        rep = C.import_text(json.dumps(data))
        self.assertEqual(rep["mcp"]["imported"], 3)
        fs = C.get_capability("mcp", "fs")
        self.assertEqual(fs["spec"]["transport"], "stdio")
        self.assertEqual(fs["spec"]["command"], "npx")
        web = C.get_capability("mcp", "web")
        self.assertEqual(web["spec"]["transport"], "http")
        exported = C.mcp_to_config(C.list_capabilities(kind="mcp"))
        self.assertEqual(exported["mcpServers"]["fs"]["command"], "npx")
        self.assertEqual(exported["mcpServers"]["web"]["type"], "http")
        self.assertEqual(exported["mcpServers"]["events"]["type"], "sse")

    def test_mcp_rejects_bad_transport(self):
        with self.assertRaises(ValueError):
            C.normalize_mcp({"command": ""})
        with self.assertRaises(ValueError):
            C.normalize_mcp({"url": "ftp://x"})
        with self.assertRaises(ValueError):
            C.normalize_mcp({"transport": "grpc", "url": "https://x"})
        with self.assertRaises(ValueError):
            C.import_text(json.dumps({"mcpServers": {"bad": {"command": ""}}}))

    def test_component_types(self):
        rep = C.import_text(json.dumps({
            "omni_bundle": 1,
            "components": [
                {"name": "查天气", "summary": "查询", "spec": {"type": "http", "url": "https://w.example/api"}},
                {"name": "跑脚本", "spec": {"type": "command", "command": "python", "args": ["-V"]}},
                {"name": "摘要模板", "spec": {"type": "prompt", "template": "总结 {{text}}"}},
            ],
        }))
        self.assertEqual(rep["components"]["imported"], 3)
        self.assertEqual(C.get_capability("component", "查天气")["spec"]["method"], "GET")
        self.assertEqual(C.get_capability("component", "摘要模板")["spec"]["template"], "总结 {{text}}")
        with self.assertRaises(ValueError):
            C.normalize_component({"type": "unknown"})

    def test_conflict_policies_skip_overwrite_rename(self):
        C.save_capability("skill", "a", spec={"description": "d"}, body="v1")
        b = {"omni_bundle": 1, "skills": [{"name": "a", "spec": {"description": "d"}, "body": "v2"}],
             "patterns": [{"name": "p", "body": "b"}]}
        store.save_pattern("p", "old", "s")
        rep = C.import_bundle(b, on_conflict="skip")
        self.assertEqual(rep["skills"]["skipped"], 1)
        self.assertEqual(rep["patterns"]["skipped"], 1)
        self.assertEqual(C.get_capability("skill", "a")["body"], "v1")
        rep = C.import_bundle(b, on_conflict="overwrite")
        self.assertEqual(C.get_capability("skill", "a")["version"], 2)
        self.assertEqual(C.get_capability("skill", "a")["body"], "v2")
        self.assertEqual(store.get_pattern("p")["version"], 2)
        rep = C.import_bundle(b, on_conflict="rename")
        self.assertEqual(rep["skills"]["renamed"], ["a -> a-2"])
        self.assertEqual(rep["patterns"]["renamed"], ["p -> p-2"])
        self.assertIsNotNone(C.get_capability("skill", "a-2"))
        self.assertIsNotNone(store.get_pattern("p-2"))

    def test_bundle_export_and_full_roundtrip(self):
        C.save_capability("skill", "s1", spec={"description": "d"}, body="b")
        C.save_capability("mcp", "m1", spec={"command": "echo", "args": ["hi"]})
        C.save_capability("component", "c1", spec={"type": "prompt", "template": "t"})
        store.save_pattern("p1", "正文", "摘要")
        bundle = C.export_bundle()
        self.assertEqual(bundle["omni_bundle"], 1)
        self.assertEqual(len(bundle["patterns"]), 1)
        self.assertEqual(len(bundle["skills"]), 1)
        self.assertEqual(len(bundle["mcp"]), 1)
        self.assertEqual(len(bundle["components"]), 1)
        # 全量删除后导回
        C.delete_capability("skill", "s1")
        C.delete_capability("mcp", "m1")
        C.delete_capability("component", "c1")
        rep = C.import_bundle(bundle)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["skills"]["imported"], 1)
        self.assertEqual(rep["mcp"]["imported"], 1)
        self.assertEqual(rep["components"]["imported"], 1)
        self.assertEqual(rep["patterns"]["skipped"], 1)
        self.assertEqual(C.get_capability("mcp", "m1")["spec"]["command"], "echo")

    def test_pattern_markdown_export_import(self):
        store.save_pattern("数据优先", "结论给数字。", "数字支撑")
        p = store.get_pattern("数据优先")
        md = C.pattern_to_markdown(p)
        self.assertIn("pattern: 数据优先", md)
        rep = C.import_text(md, on_conflict="rename")
        self.assertEqual(rep["patterns"]["imported"], 1)
        self.assertEqual(rep["patterns"]["renamed"], ["数据优先 -> 数据优先-2"])
        p2 = store.get_pattern("数据优先-2")
        self.assertEqual(p2["body"], "结论给数字。")
        self.assertEqual(p2["summary"], "数字支撑")

    def test_unknown_format_rejected(self):
        with self.assertRaises(ValueError):
            C.import_text("hello world")
        with self.assertRaises(ValueError):
            C.import_text("")
        with self.assertRaises(ValueError):
            C.import_text('{"foo": 1}')

    def test_capability_status_and_delete(self):
        c = C.save_capability("skill", "t", spec={"description": "d"}, body="b", status="draft")
        self.assertEqual(c["status"], "draft")
        with self.assertRaises(ValueError):
            C.set_capability_status("skill", "t", "bogus")
        self.assertEqual(C.set_capability_status("skill", "t", "disabled")["status"], "disabled")
        self.assertTrue(C.delete_capability("skill", "t"))
        self.assertFalse(C.delete_capability("skill", "t"))


class FakeEvolveComplete:
    def __init__(self, reply=None):
        self.reply = reply if reply is not None else {}
        self.calls = []

    def __call__(self, registry, tier, messages, temperature=0.7, **kw):
        self.calls.append(messages)
        text = self.reply if isinstance(self.reply, str) else json.dumps(self.reply, ensure_ascii=False)
        return providers.ChatResult(text=text, model=f"fake/{tier}", prompt_tokens=12, completion_tokens=8)


class FakeKernelComplete:
    """自我进化器脚本：按序返回工具动作 JSON。"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.i = 0
        self.calls = []

    def __call__(self, registry, tier, messages, temperature=0.7, **kw):
        self.calls.append([dict(m) for m in messages])
        r = self.replies[min(self.i, len(self.replies) - 1)]
        self.i += 1
        text = r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)
        return providers.ChatResult(text=text, model=f"fake/{tier}", prompt_tokens=10, completion_tokens=5)


class TestEvolve(Base):
    def _project(self):
        root = self.tmp / "proj"
        (root / "omni" / "static").mkdir(parents=True)
        (root / "config").mkdir(parents=True)
        (root / "tests").mkdir(parents=True)
        (root / "omni" / "web.py").write_text("VALUE = 1\n\n\ndef hi():\n    return VALUE\n", encoding="utf-8")
        (root / "omni" / "static" / "index.html").write_text(
            "<!DOCTYPE html><html><body>" + "x" * 600 + "</body></html>", encoding="utf-8"
        )
        roles = {
            "version": 1,
            "roles": {
                "oct": {"tier": "mid", "system": "你是编排者，按既定动作格式输出。"},
                "subagent": {"tier": "mid", "system": "你是子 agent，直接输出成果。"},
                "compressor": {"tier": "weak", "system": "你是上下文压缩器，输出摘要。"},
            },
        }
        (root / "config" / "roles.json").write_text(json.dumps(roles, ensure_ascii=False), encoding="utf-8")
        cfg.ROOT = root
        return root

    def _branches(self):
        _rc, out, _err = vcs._run(cfg.ROOT, ["branch", "--list", "omni/evo/*"], check=False)
        return out

    def test_generate_skill_promoted_and_listed_in_oct_prompt(self):
        fake = FakeEvolveComplete({
            "name": "代码审阅",
            "description": "逐行审查代码问题",
            "summary": "审查代码",
            "body": "1. 读代码\n2. 列问题",
        })
        rec = evolve.propose("skill", "生成代码审阅技能", registry=REG, complete=fake)
        self.assertEqual(rec["status"], "promoted")
        self.assertTrue(rec["gate"]["ok"])
        self.assertEqual(rec["tokens"], 20)
        cap = C.get_capability("skill", "代码审阅")
        self.assertEqual(cap["source"], "omni")
        self.assertEqual(cap["body"], "1. 读代码\n2. 列问题")
        self.assertEqual(len(evolve.list_evolutions()), 1)
        self.assertIn("1. 读代码\n2. 列问题", fake.calls[0][1]["content"] + json.dumps(rec["spec"], ensure_ascii=False) + rec["body"])

    def test_generate_invalid_skill_rejected(self):
        fake = FakeEvolveComplete({"name": "坏技能", "description": "", "body": ""})
        rec = evolve.propose("skill", "生成空技能", registry=REG, complete=fake)
        self.assertEqual(rec["status"], "rejected")
        self.assertFalse(rec["gate"]["ok"])
        self.assertIsNone(C.get_capability("skill", "坏技能"))

    def test_generate_mcp_and_component(self):
        fake = FakeEvolveComplete({
            "name": "fetch-srv",
            "summary": "抓取服务",
            "server": {"transport": "stdio", "command": "npx", "args": ["-y", "fetch"]},
        })
        rec = evolve.propose("mcp", "生成抓取 MCP", registry=REG, complete=fake)
        self.assertEqual(rec["status"], "promoted")
        self.assertEqual(C.get_capability("mcp", "fetch-srv")["spec"]["command"], "npx")

        fake2 = FakeEvolveComplete({
            "name": "天气接口",
            "summary": "查天气",
            "spec": {"type": "http", "url": "https://w.example/api", "method": "GET"},
        })
        rec2 = evolve.propose("component", "生成天气组件", registry=REG, complete=fake2)
        self.assertEqual(rec2["status"], "promoted")
        self.assertEqual(C.get_capability("component", "天气接口")["spec"]["type"], "http")

    def test_generate_unparseable_rejected(self):
        fake = FakeEvolveComplete("这不是 JSON")
        rec = evolve.propose("skill", "x", registry=REG, complete=fake)
        self.assertEqual(rec["status"], "rejected")
        self.assertIn("无法解析", rec["gate"]["errors"][0])

    def test_pattern_created_listed_and_rolled_back(self):
        body = "一、先给结论。二、列三条依据。三、给下一步动作与验收标准。四、标注不确定项。"
        fake = FakeEvolveComplete({"name": "复盘型 v1", "summary": "先复盘再结论", "body": body})
        rec = evolve.propose("pattern", "新建一个复盘型 pattern：先复盘再给结论", registry=REG, complete=fake)
        self.assertEqual(rec["status"], "applied")
        self.assertTrue(rec["gate"]["ok"])
        self.assertEqual(rec["name"], "复盘型")
        p = store.get_pattern("复盘型")
        self.assertEqual(p["source"], "omni")
        self.assertEqual(p["body"], body)
        self.assertEqual(p["version"], 1)
        rb = evolve.rollback(rec["id"])
        self.assertEqual(rb["status"], "rolled_back")
        self.assertIsNone(store.get_pattern("复盘型"))

    def test_pattern_name_collision_renames_unless_revision_requested(self):
        old_body = "旧版正文：先给数字再给结论，并注明来源与单位。"
        store.save_pattern("数据优先", old_body, "旧摘要")
        body2 = "新版正文：先给数字、来源与单位，缺数据须标注不确定并单列。"
        fake = FakeEvolveComplete({"name": "数据优先", "summary": "新版", "body": body2})
        rec = evolve.propose("pattern", "新建一个数据优先 pattern", registry=REG, complete=fake)
        self.assertEqual(rec["name"], "数据优先-2")
        self.assertEqual(rec["gate"]["renamed_from"], "数据优先")
        self.assertEqual(store.get_pattern("数据优先")["body"], old_body)
        self.assertEqual(store.get_pattern("数据优先-2")["body"], body2)

        fake2 = FakeEvolveComplete({"name": "数据优先", "summary": "修订版", "body": body2 + "补充。"})
        rec2 = evolve.propose("pattern", "修订数据优先 pattern，补充来源要求", name="数据优先", registry=REG, complete=fake2)
        self.assertEqual(rec2["name"], "数据优先")
        self.assertEqual(store.get_pattern("数据优先")["version"], 2)
        self.assertIn("补充", store.get_pattern("数据优先")["body"])
        rb = evolve.rollback(rec2["id"])
        self.assertEqual(rb["status"], "rolled_back")
        self.assertEqual(store.get_pattern("数据优先")["body"], old_body)

    def test_pattern_invalid_rejected(self):
        fake = FakeEvolveComplete({"name": "坏模式", "summary": "x", "body": "太短"})
        rec = evolve.propose("pattern", "新建坏模式", registry=REG, complete=fake)
        self.assertEqual(rec["status"], "rejected")
        self.assertIsNone(store.get_pattern("坏模式"))

    def test_kernel_fork_gate_merge_and_rollback(self):
        root = self._project()
        fake = FakeKernelComplete([
            {"actions": [{"tool": "read", "path": "omni/web.py"}]},
            {"actions": [{"tool": "patch", "path": "omni/web.py", "edits": [{"old": "VALUE = 1", "new": "VALUE = 2"}]}]},
            {"actions": [{"tool": "done", "summary": "把 VALUE 改为 2"}]},
        ])
        seen = {}

        def runner(fork_dir):
            seen["fork_val"] = (Path(fork_dir) / "omni" / "web.py").read_text(encoding="utf-8")
            seen["main_val"] = (root / "omni" / "web.py").read_text(encoding="utf-8")
            return True, "回归通过"

        rec = evolve.propose("kernel", "把 omni/web.py 的 VALUE 改为 2", registry=REG, complete=fake, gate_runner=runner)
        self.assertEqual(rec["status"], "applied", rec.get("gate"))
        self.assertTrue(rec["gate"]["ok"])
        self.assertEqual(rec["gate"]["changed"], ["omni/web.py"])
        self.assertEqual(rec["gate"]["regression"], "pass")
        self.assertIn("VALUE = 2", seen["fork_val"])
        self.assertIn("VALUE = 1", seen["main_val"])
        self.assertIn("VALUE = 1", fake.calls[1][-1]["content"])
        self.assertIn("VALUE = 2", (root / "omni" / "web.py").read_text(encoding="utf-8"))
        self.assertTrue(rec["gate"]["merge_commit"])
        self.assertFalse(Path(rec["spec"]["fork_dir"]).exists())
        self.assertEqual(self._branches(), "")

        rb = evolve.rollback(rec["id"])
        self.assertEqual(rb["status"], "rolled_back")
        self.assertIn("VALUE = 1", (root / "omni" / "web.py").read_text(encoding="utf-8"))
        self.assertTrue(rb["gate"]["revert_commit"])

    def test_kernel_gate_fail_rejected_and_main_unchanged(self):
        root = self._project()
        fake = FakeKernelComplete([
            {"actions": [{"tool": "patch", "path": "omni/web.py", "edits": [{"old": "VALUE = 1", "new": "VALUE = 2"}]}]},
            {"actions": [{"tool": "done", "summary": "改 VALUE"}]},
        ])
        rec = evolve.propose("kernel", "改 VALUE", registry=REG, complete=fake, gate_runner=lambda d: (False, "回归失败"))
        self.assertEqual(rec["status"], "rejected")
        self.assertEqual(rec["gate"]["regression"], "fail")
        self.assertIn("VALUE = 1", (root / "omni" / "web.py").read_text(encoding="utf-8"))
        self.assertFalse(Path(rec["spec"]["fork_dir"]).exists())
        self.assertEqual(self._branches(), "")

    def test_kernel_denied_path_syntax_error_and_unchanged(self):
        root = self._project()
        (root / "apikey.txt").write_text("secret\n", encoding="utf-8")
        fake = FakeKernelComplete([
            {"actions": [
                {"tool": "write", "path": "apikey.txt", "content": "x"},
                {"tool": "write", "path": "omni/bad.py", "content": "def x(:\n"},
            ]},
            {"actions": [{"tool": "done", "summary": "越权尝试"}]},
        ])
        rec = evolve.propose("kernel", "尝试改受保护文件并写坏语法", registry=REG, complete=fake, gate_runner=lambda d: (True, "ok"))
        self.assertEqual(rec["status"], "rejected")
        self.assertIn("omni/bad.py", " ".join(rec["gate"]["errors"]))
        self.assertEqual((root / "apikey.txt").read_text(encoding="utf-8"), "secret\n")
        self.assertFalse((root / "omni" / "bad.py").exists())
        self.assertIn("VALUE = 1", (root / "omni" / "web.py").read_text(encoding="utf-8"))

        fake2 = FakeKernelComplete([
            {"actions": [{"tool": "write", "path": "apikey.txt", "content": "x"}]},
            {"actions": [{"tool": "done", "summary": "只碰受保护文件"}]},
        ])
        rec2 = evolve.propose("kernel", "只写受保护文件", registry=REG, complete=fake2, gate_runner=lambda d: (True, "ok"))
        self.assertEqual(rec2["status"], "rejected")
        self.assertIn("未产生任何文件改动", " ".join(rec2["gate"]["errors"]))
        self.assertEqual((root / "apikey.txt").read_text(encoding="utf-8"), "secret\n")

    def test_kernel_roles_and_frontend_edits_accepted(self):
        root = self._project()
        roles_path = root / "config" / "roles.json"
        new_roles = json.loads(roles_path.read_text(encoding="utf-8"))
        new_roles["roles"]["subagent"]["system"] = "你是子 agent，直接输出成果并标注依据。"
        fake = FakeKernelComplete([
            {"actions": [
                {"tool": "write", "path": "config/roles.json", "content": json.dumps(new_roles, ensure_ascii=False)},
                {"tool": "patch", "path": "omni/static/index.html", "edits": [{"old": "x" * 600, "new": "y" * 600}]},
            ]},
            {"actions": [{"tool": "done", "summary": "改提示词与首页"}]},
        ])
        rec = evolve.propose("kernel", "改子 agent 提示词与首页占位", registry=REG, complete=fake, gate_runner=lambda d: (True, "ok"))
        self.assertEqual(rec["status"], "applied", rec.get("gate"))
        self.assertEqual(sorted(rec["gate"]["changed"]), ["config/roles.json", "omni/static/index.html"])
        self.assertIn("标注依据", json.loads(roles_path.read_text(encoding="utf-8"))["roles"]["subagent"]["system"])
        self.assertIn("y" * 600, (root / "omni" / "static" / "index.html").read_text(encoding="utf-8"))

    def test_kernel_single_writer_blocks_second_fork(self):
        root = self._project()
        vcs.ensure_repo(root)
        active_dir = self.tmp / "data" / "evo" / "e_active"
        active_dir.mkdir(parents=True, exist_ok=True)
        evolve._save_evolution({
            "id": "e_active", "kind": "kernel", "name": "active", "request": "x",
            "spec": {"branch": "omni/evo/e_active", "fork_dir": str(active_dir), "base": "x"},
            "body": "", "summary": "", "status": "forked", "gate": {"ok": False, "errors": []},
            "target": "", "tokens": 0, "model": "", "created_at": evolve._now(), "decided_at": None,
        })
        fake = FakeKernelComplete([{"actions": [{"tool": "done", "summary": "x"}]}])
        rec = evolve.propose("kernel", "第二次 fork", registry=REG, complete=fake, gate_runner=lambda d: (True, "ok"))
        self.assertEqual(rec["status"], "rejected")
        self.assertIn("e_active", rec["gate"]["errors"][0])
        rej = evolve.reject("e_active", "清理")
        self.assertEqual(rej["status"], "rejected")


class TestOctEvolve(Base):
    def _fake(self):
        state = {"n": 0}

        def complete(registry, tier, messages, temperature=0.7, **kw):
            sys = messages[0]["content"]
            if "OMNI 的能力生成器" in sys:
                text = json.dumps({
                    "name": "事实核查",
                    "description": "核对断言与来源",
                    "summary": "事实核查技能",
                    "body": "逐条核对数字与来源。",
                }, ensure_ascii=False)
            elif "orchestrator（oct）" in sys:
                state["n"] += 1
                if state["n"] == 1:
                    text = json.dumps({
                        "action": "evolve",
                        "kind": "skill",
                        "name": "事实核查",
                        "instruction": "生成事实核查技能",
                        "reason": "缺技能",
                    }, ensure_ascii=False)
                else:
                    text = json.dumps({"action": "answer", "text": "完成", "reason": "交付"}, ensure_ascii=False)
                    state["last_oct"] = messages[1]["content"]
            else:
                text = '{"score": 8, "reason": "好"}'
            return providers.ChatResult(text=text, model=f"fake/{tier}", prompt_tokens=10, completion_tokens=5)

        return complete, state

    def test_oct_evolve_action_creates_capability(self):
        complete, state = self._fake()
        res = orchestrator.run(
            "需要事实核查能力时先登记再作答",
            "quick",
            budget_tokens=4000,
            registry=REG,
            policy=cfg.load_policy(),
            roles=cfg.load_roles(),
            complete=complete,
            async_sidecar=False,
        )
        self.assertEqual(res.status, "done")
        cap = C.get_capability("skill", "事实核查")
        self.assertIsNotNone(cap)
        self.assertEqual(cap["source"], "omni")
        evos = evolve.list_evolutions()
        self.assertEqual(len(evos), 1)
        self.assertEqual(evos[0]["status"], "promoted")
        decs = store.task_decisions(res.task_id)
        self.assertTrue(any(d["dtype"] == "evolve" for d in decs))
        # 第二次运行前提示含已注册能力
        span = store.get_task(res.task_id)
        self.assertTrue(span)
        complete2, state2 = self._fake()
        orchestrator.run(
            "再次运行", "quick", budget_tokens=4000, registry=REG,
            policy=cfg.load_policy(), roles=cfg.load_roles(), complete=complete2, async_sidecar=False,
        )
        self.assertIn("事实核查", state2["last_oct"])

    def test_parse_evolve_rejects_bad_kind_or_missing_request(self):
        self.assertIsNone(kernel.parse_action('{"action":"evolve","kind":"nope","instruction":"x"}'))
        self.assertIsNone(kernel.parse_action('{"action":"evolve","kind":"skill"}'))
        a = kernel.parse_action('{"action":"evolve","kind":"mcp","instruction":"做服务","name":"s"}')
        self.assertEqual(a.args, {"kind": "mcp", "request": "做服务", "name": "s", "reason": ""})
        b = kernel.parse_action('{"action":"evolve","kind":"pattern","name":"短剧","asset_id":"a_123"}')
        self.assertEqual(b.args["asset_id"], "a_123")
        self.assertEqual(b.args["request"], "")

    def test_propose_pattern_from_source_text_skips_generation(self):
        body = (
            "# Pattern：短剧模式 v1\n\n**一句话定位：** 按阶段门禁推进短剧生产。\n\n"
            "一、先锁定题材与集数。二、逐集写分镜并标注时长。三、样片通过后批量生成。"
        )

        def boom(*a, **k):
            raise AssertionError("引用素材时不应再调用模型")

        rec = evolve.propose(
            "pattern", "按素材登记短剧模式", name="短剧模式", source_text=body,
            registry=REG, complete=boom,
        )
        self.assertEqual(rec["status"], "applied")
        p = store.get_pattern("短剧模式")
        self.assertEqual(p["body"], body)
        self.assertIn("一句话定位", p["summary"])
        self.assertNotIn("Pattern：", p["summary"])
        self.assertEqual(rec["tokens"], 0)

    def test_propose_pattern_reports_truncation(self):
        def fake(registry, tier, messages, temperature=0.7, **kw):
            return providers.ChatResult(
                text='{"name":"x","body":"半截', model="fake", prompt_tokens=5, completion_tokens=8000,
                finish_reason="length",
            )

        rec = evolve.propose("pattern", "新建模式", registry=REG, complete=fake)
        self.assertEqual(rec["status"], "rejected")
        self.assertIn("截断", rec["gate"]["errors"][0])

    def test_oct_evolve_pattern_uses_asset_id(self):
        body = "阶段一：对齐题材与集数。阶段二：分镜与样片。阶段三：全片量产。每阶段出门禁判定。"
        state = {"n": 0, "oct": []}

        def complete(registry, tier, messages, temperature=0.7, **kw):
            sysc = messages[0]["content"]
            if "orchestrator（oct）" in sysc:
                user = messages[1]["content"]
                state["oct"].append(user)
                state["n"] += 1
                if state["n"] == 1:
                    text = json.dumps({
                        "action": "spawn_swarm",
                        "tasks": [{"name": "正文", "task": "写短剧模式正文"}],
                    }, ensure_ascii=False)
                elif state["n"] == 2:
                    import re as _re
                    m = _re.search(r"- (a_[0-9a-f]+) \| subagent \| 正文", user)
                    self_ok = m.group(1) if m else ""
                    text = json.dumps({
                        "action": "evolve", "kind": "pattern", "name": "短剧模式",
                        "asset_id": self_ok, "reason": "以素材为正文",
                    }, ensure_ascii=False)
                else:
                    text = json.dumps({"action": "answer", "text": "完成", "reason": "交付"}, ensure_ascii=False)
            elif "子 agent" in sysc:
                text = body
            else:
                text = '{"score": 8, "reason": "好"}'
            return providers.ChatResult(text=text, model=f"fake/{tier}", prompt_tokens=10, completion_tokens=5)

        res = orchestrator.run(
            "新建短剧 pattern", "quick", budget_tokens=4000, registry=REG,
            policy=cfg.load_policy(), roles=cfg.load_roles(), complete=complete, async_sidecar=False,
        )
        self.assertEqual(res.status, "done")
        p = store.get_pattern("短剧模式")
        self.assertIsNotNone(p)
        self.assertEqual(p["body"], body)
        self.assertEqual(p["source"], "omni")
        decs = [d for d in store.task_decisions(res.task_id) if d["dtype"] == "evolve"]
        self.assertEqual(len(decs), 1)
        det = decs[0]["detail"]
        if isinstance(det, str):
            det = json.loads(det)
        self.assertTrue(det["asset"].startswith("a_"))

    def test_oct_evolve_pattern_creates_pattern(self):
        state = {"n": 0}
        body = "一、先给结论。二、列依据与来源。三、给下一步动作与验收标准。"

        def complete(registry, tier, messages, temperature=0.7, **kw):
            sysc = messages[0]["content"]
            if "OMNI 的能力生成器" in sysc:
                text = json.dumps({"name": "速答型", "summary": "先结论后依据", "body": body}, ensure_ascii=False)
            elif "orchestrator（oct）" in sysc:
                state["n"] += 1
                if state["n"] == 1:
                    text = json.dumps({
                        "action": "evolve", "kind": "pattern", "name": "速答型",
                        "instruction": "新建速答型 pattern：先给结论再列依据", "reason": "用户要求",
                    }, ensure_ascii=False)
                else:
                    state["last_oct"] = messages[1]["content"]
                    text = json.dumps({"action": "answer", "text": "已新建模式", "reason": "完成"}, ensure_ascii=False)
            else:
                text = '{"score": 8, "reason": "好"}'
            return providers.ChatResult(text=text, model=f"fake/{tier}", prompt_tokens=10, completion_tokens=5)

        res = orchestrator.run(
            "新建一个速答型 pattern：先给结论再列依据", "quick", budget_tokens=4000, registry=REG,
            policy=cfg.load_policy(), roles=cfg.load_roles(), complete=complete, async_sidecar=False,
        )
        self.assertEqual(res.status, "done")
        p = store.get_pattern("速答型")
        self.assertIsNotNone(p)
        self.assertEqual(p["source"], "omni")
        self.assertEqual(p["body"], body)
        self.assertEqual(evolve.list_evolutions()[0]["status"], "applied")
        decs = store.task_decisions(res.task_id)
        self.assertTrue(any(d["dtype"] == "evolve" for d in decs))
        self.assertIn("速答型", state["last_oct"])
        a = kernel.parse_action('{"action":"evolve","kind":"pattern","instruction":"建模式"}')
        self.assertEqual(a.args["kind"], "pattern")


if __name__ == "__main__":
    unittest.main()
