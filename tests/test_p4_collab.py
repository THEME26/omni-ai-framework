"""P4 共编与进化离线测试：画布工具、版本差异、端口类型词与 evolve 新提案（不联网）。"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from omni import auth, canvas, capabilities as C, config as cfg, evolve, graph_tools, kernel, orchestrator, providers, store
from omni.config import ModelSpec, Registry

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import register_media_components as R  # noqa: E402

REG = Registry(
    tiers={
        "strong": ModelSpec("strong", "fake", "m-strong"),
        "mid": ModelSpec("mid", "fake", "m-mid"),
        "weak": ModelSpec("weak", "fake", "m-weak"),
    },
    providers={"fake": {"base_url": "http://127.0.0.1:1", "api_key_env": ""}},
)


class FakeComplete:
    """按系统提示路由：oct 按脚本动作，能力生成器按 kind 脚本返回，评审给分。"""

    def __init__(self, actions=None, evolve_replies=None):
        self.actions = list(actions or [])
        self.evolve_replies = list(evolve_replies or [])
        self.oct_i = 0
        self.evo_i = 0
        self.oct_users: list[str] = []
        self.evolve_users: list[str] = []

    def __call__(self, registry, tier, messages, temperature=0.7, **kw):
        system = messages[0]["content"]
        if "orchestrator（oct）" in system:
            self.oct_users.append(messages[1]["content"])
            a = self.actions[min(self.oct_i, len(self.actions) - 1)] if self.actions else {"action": "answer", "text": "完成"}
            self.oct_i += 1
            if callable(a):
                a = a(messages[1]["content"])
            text = a if isinstance(a, str) else json.dumps(a, ensure_ascii=False)
        elif "能力生成器" in system:
            self.evolve_users.append(messages[1]["content"])
            r = self.evolve_replies[min(self.evo_i, len(self.evolve_replies) - 1)]
            self.evo_i += 1
            if callable(r):
                r = r(messages[1]["content"])
            text = r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)
        elif "独立评审" in system:
            text = '{"score": 8.0, "reason": "符合"}'
        elif "压缩器" in system:
            text = "摘要"
        elif "子 agent" in system:
            text = "子任务成果"
        else:
            text = "其他"
        return providers.ChatResult(text=text, model=f"fake/{tier}", prompt_tokens=10, completion_tokens=5, latency_ms=1)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omni_p4_"))
        self._old = (cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR, cfg.CONFIG_DIR, cfg.WORKSPACE_DIR)
        cfg.DATA_DIR = self.tmp / "data"
        cfg.DB_PATH = cfg.DATA_DIR / "omni.db"
        cfg.BLOB_DIR = cfg.DATA_DIR / "blobs"
        cfg.WORKSPACE_DIR = cfg.DATA_DIR / "workspace"
        cfg.CONFIG_DIR = self.tmp / "config"
        (cfg.CONFIG_DIR / "contracts").mkdir(parents=True, exist_ok=True)
        (cfg.CONFIG_DIR / "templates").mkdir(parents=True, exist_ok=True)
        for name in ("policy.json", "models.json", "roles.json"):
            shutil.copy(ROOT / "config" / name, cfg.CONFIG_DIR / name)
        for sub in ("contracts", "templates"):
            for p in sorted((ROOT / "config" / sub).glob("*.json")):
                shutil.copy(p, cfg.CONFIG_DIR / sub / p.name)
        os.environ.pop("DASHSCOPE_API_KEY", None)
        store.init_db()
        self.uid = auth.create_user("alice", "password12")["id"]
        self.uid2 = auth.create_user("bob", "password12")["id"]
        auth.add_api_key(self.uid, "dashscope", "sk-alice-test-key")
        for name, (summary, spec) in R.build_specs(base_url="http://127.0.0.1:1").items():
            C.save_capability("component", name, spec=spec, summary=summary)
        C.save_capability(
            "component",
            "text_prompt",
            spec={
                "type": "prompt",
                "template": "标题：{{topic}}",
                "inputs": {"topic": {"required": True}},
                "ports": {"inputs": [{"name": "topic", "type": "text", "required": True, "bind": "topic"}],
                          "outputs": [{"name": "out", "type": "text"}]},
            },
            summary="简单提示词组件",
        )
        self.policy = cfg.load_policy()
        self.roles = cfg.load_roles()

    def tearDown(self):
        for k in ("DATA_DIR", "DB_PATH", "BLOB_DIR", "CONFIG_DIR", "WORKSPACE_DIR"):
            setattr(cfg, k, self._old[("DATA_DIR", "DB_PATH", "BLOB_DIR", "CONFIG_DIR", "WORKSPACE_DIR").index(k)])
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_canvas(self, title: str = "P4 两镜短片") -> str:
        values = {
            "shot1_prompt": "镜头一：雨夜街头",
            "shot2_prompt": "镜头二：霓虹灯下",
            "narration": "第一句旁白",
            "filename": "p4_test.mp4",
        }
        cv = canvas.create_from_template("short_drama_two_shots", values, owner_id=self.uid, title=title)
        return cv["id"]

    def run_oct(self, actions, evolve_replies=None, requirement="写一段说明", dial="quick"):
        fake = FakeComplete(actions, evolve_replies)
        res = orchestrator.run(
            requirement,
            dial,
            registry=REG,
            policy=self.policy,
            roles=self.roles,
            complete=fake,
            async_sidecar=False,
            user_id=self.uid,
        )
        return res, fake


class TestDiffAndPortTypes(Base):
    def test_diff_graphs_nodes_edges_params_and_versions(self):
        cid = self.make_canvas()
        cv1 = canvas.get_canvas(cid, self.uid)
        ops = [
            {"op": "update_node", "id": "shot1_t2i", "set_params": {"prompt": "镜头一：雨夜霓虹街头"}},
            {"op": "add_node", "id": "extra", "title": "标题文案", "capability": "text_prompt",
             "params": {"topic": "短剧标题"}},
            {"op": "add_edge", "id": "e9", "from": ["extra", "out"], "to": ["final", "subtitles"], "slot": 0},
            {"op": "remove_edge", "id": "e5"},
            {"op": "set_group", "id": "g_shot1", "set_params": {"duration": 3}},
        ]
        res = canvas.apply_ops(cid, self.uid, cv1["version"], ops, note="改镜头一并加字幕文案", source="ai")
        self.assertTrue(res["changed"])
        self.assertEqual(res["version"], 2)
        cv2 = canvas.get_canvas(cid, self.uid)

        d = canvas.diff_graphs(cv1["graph"], cv2["graph"])
        s = d["summary"]
        self.assertEqual((s["nodes_added"], s["nodes_removed"], s["nodes_changed"]), (1, 0, 1), s)
        self.assertEqual((s["edges_added"], s["edges_removed"], s["edges_changed"]), (1, 1, 0), s)
        self.assertEqual((s["groups_added"], s["groups_removed"], s["groups_changed"]), (0, 0, 1), s)
        self.assertEqual(d["nodes"]["added"][0]["id"], "extra")
        ch = d["nodes"]["changed"][0]
        self.assertEqual(ch["id"], "shot1_t2i")
        self.assertEqual(ch["changes"][0]["field"], "params.prompt")
        self.assertEqual(ch["changes"][0]["old"], "镜头一：雨夜街头")
        self.assertEqual(ch["changes"][0]["new"], "镜头一：雨夜霓虹街头")
        self.assertEqual(d["edges"]["added"][0]["slot"], 0)
        self.assertEqual(d["edges"]["removed"][0]["id"], "e5")
        self.assertEqual(d["groups"]["changed"][0]["changes"][0]["field"], "params.duration")
        self.assertTrue(any("+ 节点 extra" in t for t in d["text"]))
        self.assertTrue(any("params.prompt" in t for t in d["text"]))

        dv = canvas.diff_versions(cid, self.uid, 1, 2)
        self.assertEqual(dv["from_version"], 1)
        self.assertEqual(dv["to_version"], 2)
        self.assertEqual(dv["to"]["source"], "ai")
        self.assertEqual(dv["summary"]["total"], s["total"])
        # from=0 表示与空图比较：v1 是模板创建的全部新增
        d0 = canvas.diff_versions(cid, self.uid, 0, 1)
        self.assertEqual(d0["summary"]["nodes_added"], 6)
        self.assertEqual(d0["summary"]["edges_added"], 5)
        self.assertEqual(d0["summary"]["groups_added"], 2)
        # 不存在的版本 / 越权访问
        with self.assertRaises(canvas.CanvasError):
            canvas.diff_versions(cid, self.uid, 1, 99)
        with self.assertRaises(canvas.CanvasNotFound):
            canvas.diff_versions(cid, self.uid2, 1, 2)

    def test_port_type_registration_and_subtype_compatibility(self):
        C.save_capability(
            "component", "sb_maker",
            spec={"type": "prompt", "template": "生成分镜表",
                  "ports": {"outputs": [{"name": "out", "type": "storyboard"}]}},
            summary="分镜表输出",
        )
        C.save_capability(
            "component", "json_eater",
            spec={"type": "prompt", "template": "消费分镜表 {{data}}",
                  "inputs": {"data": {"required": True}},
                  "ports": {"inputs": [{"name": "data", "type": "json", "required": True, "bind": "data"}],
                            "outputs": [{"name": "out", "type": "text"}]}},
            summary="消费 JSON",
        )
        g = {"schema": 1, "nodes": [
            {"id": "m", "capability": "sb_maker", "params": {}},
            {"id": "e", "capability": "json_eater", "params": {"data": "x"}},
        ], "edges": [{"id": "e1", "from": ["m", "out"], "to": ["e", "data"]}], "groups": []}
        contract = {"id": "strict_types", "name": "严格类型", "version": 1,
                    "rules": [{"id": "port_type_mismatch", "check": "port_type", "level": "error", "params": {}}]}
        v1 = canvas.validate_graph(g, owner_id=self.uid, contract=contract)
        self.assertFalse(v1["ok"])
        self.assertTrue(any(f["code"] == "rule.port_type" for f in v1["findings"]), v1["findings"])

        saved = canvas.save_port_type("storyboard", base="json", description="分镜表", owner_id=self.uid, source="omni")
        self.assertEqual(saved["base"], "json")
        self.assertIn("storyboard", [t["name"] for t in canvas.list_port_types(self.uid)])
        # 个人类型词只对本人生效
        self.assertNotIn("storyboard", [t["name"] for t in canvas.list_port_types(self.uid2)])
        v2 = canvas.validate_graph(g, owner_id=self.uid, contract=contract)
        self.assertTrue(v2["ok"], v2["findings"])
        self.assertFalse(canvas.validate_graph(g, owner_id=self.uid2, contract=contract)["ok"])

        tmap = canvas.resolve_port_types(self.uid)
        self.assertTrue(canvas.port_type_compatible("storyboard", "json", tmap))
        self.assertFalse(canvas.port_type_compatible("json", "storyboard", tmap))
        self.assertTrue(canvas.port_type_compatible("storyboard", "any", tmap))

        with self.assertRaises(canvas.CanvasError):
            canvas.save_port_type("text", base="any", owner_id=self.uid)
        canvas.save_port_type("beat_sheet", base="storyboard", owner_id=self.uid)
        with self.assertRaises(canvas.CanvasError):
            canvas.save_port_type("storyboard", base="beat_sheet", owner_id=self.uid)
        self.assertTrue(canvas.port_type_compatible("beat_sheet", "json", canvas.resolve_port_types(self.uid)))
        self.assertTrue(canvas.delete_port_type("beat_sheet", self.uid))
        self.assertFalse(canvas.delete_port_type("beat_sheet", self.uid))

    def test_contract_save_bases_on_official_version(self):
        payload = {
            "id": "video_canvas", "name": "视频画布（修订）", "description": "修订版",
            "rules": [{"id": "need_video", "check": "output_type_present", "level": "error",
                       "params": {"types": ["video"]}}],
        }
        saved = canvas.save_contract(payload, scope="team", created_by=self.uid)
        self.assertEqual(saved["version"], 2)
        loaded = canvas.load_contract("video_canvas")
        self.assertEqual(loaded["version"], 2)
        self.assertEqual(loaded["name"], "视频画布（修订）")
        self.assertEqual(canvas.contract_versions("video_canvas"), [2])
        self.assertTrue(canvas.delete_contract_version("video_canvas", 2))
        back = canvas.load_contract("video_canvas")
        self.assertEqual(back["version"], 1)
        self.assertNotEqual(back["name"], "视频画布（修订）")
        self.assertFalse(canvas.delete_contract_version("video_canvas", 2))


class TestGraphTools(Base):
    def test_list_create_read_edit_connect_group_rebuild_diff_export(self):
        state: dict = {}
        r = graph_tools.run_tool("list", {}, owner_id=self.uid, state=state)
        self.assertTrue(r["ok"])
        self.assertEqual(r["canvases"], [])

        r = graph_tools.run_tool("read", {}, owner_id=self.uid, state=state)
        self.assertFalse(r["ok"])
        self.assertIn("未指定画布", r["error"])

        # create 从模板建画布并写入绑定
        r = graph_tools.run_tool(
            "create",
            {"title": "AI 短片", "template": "short_drama_two_shots",
             "values": {"shot1_prompt": "雨夜街头", "shot2_prompt": "霓虹灯下", "narration": "旁白一"}},
            owner_id=self.uid, state=state,
        )
        self.assertTrue(r["ok"], r)
        cid = r["canvas_id"]
        state["canvas_id"] = cid
        self.assertEqual(r["version"], 1)
        self.assertEqual(r["validation"]["ok"], True)

        r = graph_tools.run_tool("read", {}, owner_id=self.uid, state=state)
        self.assertTrue(r["ok"])
        self.assertEqual(r["title"], "AI 短片")
        self.assertEqual(len(r["graph"]["nodes"]), 6)
        self.assertEqual(len(r["graph"]["groups"]), 2)
        self.assertEqual(sorted(r["dirty"]), sorted(n["id"] for n in r["graph"]["nodes"]))
        self.assertEqual(r["recent_runs"], [])

        # add_node：缺必填参数会体现在校验里，改参数后通过
        r = graph_tools.run_tool("add_node", {"title": "标题文案", "capability": "text_prompt"}, owner_id=self.uid, state=state)
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["changed"])
        self.assertEqual(r["version"], 2)
        nid = r["node_id"]
        self.assertFalse(r["validation"]["ok"])
        self.assertTrue(any("missing_param" in e or "缺少必填参数" in e for e in r["validation"]["errors"]), r["validation"])

        r = graph_tools.run_tool("update_params", {"node": nid, "params": {"topic": "雨夜短剧"}},
                                 owner_id=self.uid, state=state)
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["validation"]["ok"], r["validation"])
        self.assertEqual(r["version"], 3)

        # connect 到 final.subtitles（有序端口，自动 slot 0）
        r = graph_tools.run_tool("connect", {"from": [nid, "out"], "to": ["final", "subtitles"]},
                                 owner_id=self.uid, state=state)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["slot"], 0)
        eid = r["edge_id"]
        self.assertTrue(r["validation"]["ok"], r["validation"])
        # 再加一条连同一端口应自动排到 slot 1
        r = graph_tools.run_tool("add_node", {"id": "extra_prompt", "title": "第二条字幕", "capability": "text_prompt",
                                              "params": {"topic": "副标题"}}, owner_id=self.uid, state=state)
        self.assertTrue(r["ok"], r)
        r = graph_tools.run_tool("connect", {"from": "extra_prompt.out", "to": "final.subtitles"},
                                 owner_id=self.uid, state=state)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["slot"], 1)
        eid2 = r["edge_id"]
        r = graph_tools.run_tool("disconnect", {"edge": eid2}, owner_id=self.uid, state=state)
        self.assertTrue(r["ok"])
        self.assertEqual(r["removed_edges"], [eid2])

        # rebuild_shot：改 prompt 命中组内图片生成节点，不覆盖 i2v 的 $group.motion
        v_before = canvas.get_canvas(cid, self.uid)["version"]
        r = graph_tools.run_tool(
            "rebuild_shot", {"group": "g_shot2", "prompt": "镜头二：海边日落", "motion": "镜头缓慢拉远"},
            owner_id=self.uid, state=state,
        )
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["prompt_nodes"], ["shot2_t2i"])
        self.assertEqual(r["version"], v_before + 1)
        cv = canvas.get_canvas(cid, self.uid)
        nodes = {n["id"]: n for n in cv["graph"]["nodes"]}
        self.assertEqual(nodes["shot2_t2i"]["params"]["prompt"], "镜头二：海边日落")
        self.assertEqual(nodes["shot2_i2v"]["params"]["prompt"], "$group.motion")
        gr = next(g for g in cv["graph"]["groups"] if g["id"] == "g_shot2")
        self.assertEqual(gr["params"]["motion"], "镜头缓慢拉远")

        # group_shots：新建组并归组
        r = graph_tools.run_tool("group_shots", {"groups": [{"id": "g_text", "title": "字幕文案",
                                                              "params": {"style": "short"},
                                                              "members": [nid, "extra_prompt"]}]},
                                 owner_id=self.uid, state=state)
        self.assertTrue(r["ok"], r)
        cv = canvas.get_canvas(cid, self.uid)
        self.assertTrue(any(g["id"] == "g_text" and g["title"] == "字幕文案" for g in cv["graph"]["groups"]))
        self.assertEqual({n["id"]: n.get("group") for n in cv["graph"]["nodes"]}["extra_prompt"], "g_text")

        # diff：最近一版相对上一版只有分组变化
        r = graph_tools.run_tool("diff", {"from": cv["version"] - 1, "to": cv["version"]}, owner_id=self.uid, state=state)
        self.assertTrue(r["ok"])
        self.assertEqual(r["summary"]["groups_added"], 1)
        self.assertEqual(r["summary"]["nodes_changed"], 2)

        # remove_node
        r = graph_tools.run_tool("remove_node", {"node": "extra_prompt"}, owner_id=self.uid, state=state)
        self.assertTrue(r["ok"], r)
        cv = canvas.get_canvas(cid, self.uid)
        self.assertNotIn("extra_prompt", {n["id"] for n in cv["graph"]["nodes"]})

        # export：存为个人模板（提升一个参数）
        r = graph_tools.run_tool(
            "export",
            {"name": "AI 两镜模板", "kind": "full", "description": "由 AI 画布保存",
             "promote": [{"node": "shot1_t2i", "param": "prompt", "name": "first_prompt", "required": True}]},
            owner_id=self.uid, state=state,
        )
        self.assertTrue(r["ok"], r)
        tid = r["template"]["id"]
        tpl = canvas.get_template(tid, owner_id=self.uid)
        self.assertEqual(tpl["scope"], "personal")
        self.assertEqual(tpl["name"], "AI 两镜模板")
        self.assertIn("first_prompt", [p["name"] for p in tpl["params_schema"]])

        # 所有 AI 编辑版本来源为 ai
        vers = [v for v in canvas.versions(cid, self.uid) if v["version"] > 1]
        self.assertTrue(vers)
        self.assertTrue(all(v["source"] == "ai" for v in vers), vers)
        self.assertTrue(any("update_params" in (v["note"] or "") for v in vers))
        self.assertTrue(any("rebuild_shot" in (v["note"] or "") for v in vers))

    def test_tool_errors_are_structured(self):
        cid = self.make_canvas()
        st = {"canvas_id": cid}
        r = graph_tools.run_tool("add_node", {"capability": "ghost"}, owner_id=self.uid, state=st)
        self.assertFalse(r["ok"])
        self.assertIn("不存在", r["error"])
        r = graph_tools.run_tool("connect", {"from": ["shot1_t2i", "image"], "to": ["ghost", "img"]}, owner_id=self.uid, state=st)
        self.assertFalse(r["ok"])
        r = graph_tools.run_tool("update_params", {"node": "nope", "params": {"a": 1}}, owner_id=self.uid, state=st)
        self.assertFalse(r["ok"])
        r = graph_tools.run_tool("nope", {}, owner_id=self.uid, state=st)
        self.assertFalse(r["ok"])
        self.assertIn("未知画布工具", r["error"])
        # 他人画布不可读写
        r = graph_tools.run_tool("read", {"canvas": cid}, owner_id=self.uid2, state={})
        self.assertFalse(r["ok"])
        self.assertIn("不存在", r["error"])
        # run 缺凭证时给出可读错误（不发起请求）
        for k in auth.list_api_keys(self.uid):
            auth.delete_api_key(self.uid, k["id"])
        r = graph_tools.run_tool("run", {}, owner_id=self.uid, state=st)
        self.assertFalse(r["ok"])
        self.assertIn("API Key", r["error"])


class TestOctGraphLoop(Base):
    def test_oct_graph_create_edit_rebuild_read_and_deliver(self):
        values = {"shot1_prompt": "雨夜街头", "shot2_prompt": "霓虹灯下", "narration": "旁白一"}
        actions = [
            {"action": "graph", "tool": "create", "template": "short_drama_two_shots",
             "values": values, "title": "AI 两镜短片", "reason": "先建画布"},
            {"action": "graph", "tool": "update_params", "node": "shot1_t2i",
             "params": {"prompt": "雨夜霓虹街头"}, "reason": "强化第一镜"},
            {"action": "graph", "tool": "rebuild_shot", "group": "g_shot2",
             "prompt": "海边日落", "motion": "镜头拉远", "reason": "重做第二镜"},
            {"action": "graph", "tool": "read", "reason": "确认画布状态"},
            {"action": "answer", "text": "画布已按两镜方案准备好"},
        ]
        res, fake = self.run_oct(actions, requirement="做一个两镜短片画布")
        self.assertEqual(res.status, "done")
        rows = canvas.list_canvases(self.uid)
        self.assertEqual(len(rows), 1)
        cid = rows[0]["id"]
        self.assertEqual(rows[0]["title"], "AI 两镜短片")
        cv = canvas.get_canvas(cid, self.uid)
        self.assertEqual(cv["version"], 3)
        vers = {v["version"]: v for v in canvas.versions(cid, self.uid)}
        self.assertEqual(vers[1]["source"], "template")
        self.assertEqual(vers[2]["source"], "ai")
        self.assertIn("update_params", vers[2]["note"])
        self.assertEqual(vers[3]["source"], "ai")
        self.assertIn("rebuild_shot", vers[3]["note"])
        nodes = {n["id"]: n for n in cv["graph"]["nodes"]}
        self.assertEqual(nodes["shot1_t2i"]["params"]["prompt"], "雨夜霓虹街头")
        self.assertEqual(nodes["shot2_t2i"]["params"]["prompt"], "海边日落")

        # 第二/三步的 oct 上下文应带当前画布与最近工具结果
        self.assertIn("当前画布", fake.oct_users[1])
        self.assertIn(cid, fake.oct_users[1])
        self.assertIn("shot1_t2i", fake.oct_users[1])
        self.assertIn("最近画布工具结果", fake.oct_users[2])
        self.assertIn("rebuild_shot", fake.oct_users[3])

        decs = store.task_decisions(res.task_id)
        graph_decs = [d for d in decs if d["dtype"] == "graph"]
        self.assertEqual([d["choice"] for d in graph_decs], ["create", "update_params", "rebuild_shot", "read"])
        self.assertTrue(all((d["detail"] or {}).get("ok") for d in graph_decs), graph_decs)
        self.assertEqual(store.get_task(res.task_id)["status"], "done")

    def test_requirement_canvas_binding_and_error_recovery(self):
        cid = self.make_canvas("绑定画布")
        actions = [
            {"action": "graph", "tool": "read"},
            {"action": "graph", "tool": "add_node", "capability": "ghost"},
            {"action": "answer", "text": "已读取"},
        ]
        res, fake = self.run_oct(actions, requirement=f"请检查画布 {cid} 的状态并说明")
        self.assertEqual(res.status, "done")
        self.assertIn(f"当前画布（action=graph 默认作用于它）：{cid}", fake.oct_users[0])
        self.assertIn("绑定画布", fake.oct_users[0])
        decs = [d for d in store.task_decisions(res.task_id) if d["dtype"] == "graph"]
        self.assertEqual(len(decs), 2)
        self.assertTrue((decs[0]["detail"] or {}).get("ok"))
        self.assertFalse((decs[1]["detail"] or {}).get("ok"))
        self.assertIn("不存在", decs[1]["reason"])
        self.assertEqual(canvas.get_canvas(cid, self.uid)["version"], 1)

    def test_oct_evolve_template_binds_user(self):
        tpl_json = {
            "name": "AI 生成两镜模板",
            "kind": "full",
            "description": "文生图到图生视频",
            "params_schema": [{"name": "p1", "type": "text", "required": True, "description": "画面提示词"}],
            "graph": {
                "nodes": [
                    {"id": "t2i", "title": "文生图", "capability": "dashscope_t2i", "params": {"prompt": "$param.p1"}},
                    {"id": "vid", "title": "图生视频", "capability": "dashscope_i2v", "params": {"prompt": "镜头推近"}},
                ],
                "edges": [{"id": "e1", "from": ["t2i", "image"], "to": ["vid", "img"]}],
                "groups": [],
            },
            "ports": {"inputs": [], "outputs": [{"name": "video", "type": "video"}]},
        }
        actions = [
            {"action": "evolve", "kind": "template", "instruction": "生成一个文生图到图生视频的两节点模板", "name": "AI 生成两镜模板"},
            {"action": "answer", "text": "模板已生成"},
        ]
        res, fake = self.run_oct(actions, evolve_replies=[tpl_json], requirement="沉淀一个两节点模板")
        self.assertEqual(res.status, "done")
        evos = evolve.list_evolutions()
        self.assertEqual(len(evos), 1)
        rec = evos[0]
        self.assertEqual(rec["kind"], "template")
        self.assertEqual(rec["status"], "applied", rec.get("gate"))
        self.assertEqual((rec["spec"] or {}).get("owner_id"), self.uid)
        tpl = canvas.get_template("AI 生成两镜模板", owner_id=self.uid)
        self.assertIsNotNone(tpl)
        self.assertEqual(tpl["scope"], "personal")
        self.assertIn("生成一个文生图到图生视频的两节点模板", fake.evolve_users[0])
        self.assertIn("params_schema", fake.evolve_users[0])


class TestEvolveCanvasProposals(Base):
    def test_evolve_template_create_revise_and_rollback(self):
        tpl1 = {
            "name": "复盘模板", "kind": "full", "description": "第一版",
            "params_schema": [{"name": "p1", "type": "text", "required": True}],
            "graph": {"nodes": [
                {"id": "t2i", "title": "文生图", "capability": "dashscope_t2i", "params": {"prompt": "$param.p1"}},
            ], "edges": [], "groups": []},
            "ports": {"inputs": [], "outputs": [{"name": "image", "type": "image"}]},
        }
        rec = evolve.propose("template", "生成单节点文生图模板", registry=REG,
                             complete=FakeComplete(evolve_replies=[tpl1]), user_id=self.uid)
        self.assertEqual(rec["status"], "applied", rec.get("gate"))
        assert rec["gate"]["ok"] and rec["gate"]["version"] == 1
        tpl = canvas.get_template("复盘模板", owner_id=self.uid)
        self.assertEqual(tpl["version"], 1)
        self.assertEqual(len(tpl["graph"]["nodes"]), 1)

        # 同名再存：版本 +1，回滚恢复上一版
        tpl2 = dict(tpl1)
        tpl2["description"] = "第二版"
        tpl2["graph"] = {"nodes": [
            {"id": "t2i", "title": "文生图", "capability": "dashscope_t2i", "params": {"prompt": "$param.p1"}},
            {"id": "vid", "title": "图生视频", "capability": "dashscope_i2v", "params": {"prompt": "推近"}},
        ], "edges": [{"id": "e1", "from": ["t2i", "image"], "to": ["vid", "img"]}], "groups": []}
        rec2 = evolve.propose("template", "修订复盘模板，补充图生视频", name="复盘模板", registry=REG,
                              complete=FakeComplete(evolve_replies=[tpl2]), user_id=self.uid)
        self.assertEqual(rec2["status"], "applied", rec2.get("gate"))
        self.assertEqual(rec2["gate"]["previous"]["version"], 1)
        self.assertEqual(canvas.get_template(rec2["spec"]["template_id"], owner_id=self.uid)["version"], 2)
        rb = evolve.rollback(rec2["id"])
        self.assertEqual(rb["status"], "rolled_back")
        tpl_now = canvas.get_template("复盘模板", owner_id=self.uid)
        self.assertEqual(tpl_now["version"], 1)
        self.assertEqual(tpl_now["description"], "第一版")
        self.assertEqual(len(tpl_now["graph"]["nodes"]), 1)

        # 非法模板被拒
        bad = {"name": "坏模板", "kind": "full", "params_schema": [], "graph": {
            "nodes": [{"id": "x", "capability": "ghost"}], "edges": [], "groups": []}}
        rec3 = evolve.propose("template", "生成坏模板", registry=REG,
                              complete=FakeComplete(evolve_replies=[bad]), user_id=self.uid)
        self.assertEqual(rec3["status"], "rejected")
        self.assertFalse(rec3["gate"]["ok"])

        # 回滚首次创建的模板（无上一版）→ 删除模板
        rb1 = evolve.rollback(rec["id"])
        self.assertEqual(rb1["status"], "rolled_back")
        self.assertIsNone(canvas.get_template("复盘模板", owner_id=self.uid))

    def test_evolve_contract_pending_approve_and_rollback(self):
        contract = {
            "id": "strict_video", "name": "严格视频契约", "description": "要求存在最终视频输出",
            "rules": [
                {"id": "need_video", "check": "output_type_present", "level": "error",
                 "params": {"types": ["video"], "terminal": True}},
                {"id": "limit_nodes", "check": "max_nodes", "level": "warn", "params": {"max": 30}},
            ],
        }
        fake = FakeComplete(evolve_replies=[contract])
        rec = evolve.propose("contract", "做一个严格视频契约", registry=REG, complete=fake, user_id=self.uid)
        self.assertEqual(rec["status"], "pending", rec.get("gate"))
        self.assertTrue(rec["gate"]["ok"])
        self.assertNotIn("strict_video", [c["id"] for c in canvas.list_contracts()])
        self.assertIn('"rules"', fake.evolve_users[0])

        app = evolve.approve(rec["id"])
        self.assertEqual(app["status"], "applied")
        self.assertEqual(app["spec"]["version"], 1)
        ids = {c["id"]: c for c in canvas.list_contracts()}
        self.assertIn("strict_video", ids)
        loaded = canvas.load_contract("strict_video")
        self.assertEqual(len(loaded["rules"]), 2)
        self.assertEqual(loaded["rules"][0]["level"], "error")

        rb = evolve.rollback(rec["id"])
        self.assertEqual(rb["status"], "rolled_back")
        self.assertNotIn("strict_video", [c["id"] for c in canvas.list_contracts()])

        # 非法规则被拒；空规则被拒
        bad = {"id": "bad_contract", "name": "坏契约", "rules": [{"id": "r", "check": "nope", "level": "error"}]}
        rec_bad = evolve.propose("contract", "生成坏契约", registry=REG,
                                 complete=FakeComplete(evolve_replies=[bad]), user_id=self.uid)
        self.assertEqual(rec_bad["status"], "rejected")
        rec_empty = evolve.propose("contract", "生成空契约", registry=REG,
                                   complete=FakeComplete(evolve_replies=[{"id": "e_c", "name": "空", "rules": []}]),
                                   user_id=self.uid)
        self.assertEqual(rec_empty["status"], "rejected")
        self.assertIn("至少", " ".join(rec_empty["gate"]["errors"]))

        # 基于官方 video_canvas 修订：批准后版本为 2，回滚恢复官方 v1
        rev = {"id": "video_canvas", "name": "视频画布 v2", "description": "加严",
               "rules": [{"id": "need_video", "check": "output_type_present", "level": "error",
                          "params": {"types": ["video"]}}]}
        rec2 = evolve.propose("contract", "修改视频画布契约", registry=REG,
                              complete=FakeComplete(evolve_replies=[rev]), user_id=self.uid)
        evolve.approve(rec2["id"])
        self.assertEqual(canvas.load_contract("video_canvas")["version"], 2)
        evolve.rollback(rec2["id"])
        self.assertEqual(canvas.load_contract("video_canvas")["version"], 1)

    def test_evolve_port_type_and_rollback(self):
        fake = FakeComplete(evolve_replies=[{"name": "storyboard", "base": "json", "description": "分镜表"}])
        rec = evolve.propose("port_type", "登记分镜表类型词", registry=REG, complete=fake, user_id=self.uid)
        self.assertEqual(rec["status"], "applied", rec.get("gate"))
        self.assertIn("storyboard", [t["name"] for t in canvas.list_port_types(self.uid)])
        self.assertTrue(canvas.port_type_compatible("storyboard", "json", canvas.resolve_port_types(self.uid)))
        rb = evolve.rollback(rec["id"])
        self.assertEqual(rb["status"], "rolled_back")
        self.assertNotIn("storyboard", [t["name"] for t in canvas.list_port_types(self.uid)])

        rec_bad = evolve.propose("port_type", "登记非法类型词", registry=REG,
                                 complete=FakeComplete(evolve_replies=[{"name": "Bad Type!", "base": "json"}]),
                                 user_id=self.uid)
        self.assertEqual(rec_bad["status"], "rejected")
        rec_bad2 = evolve.propose("port_type", "登记未知父类型", registry=REG,
                                  complete=FakeComplete(evolve_replies=[{"name": "moodboard", "base": "nope"}]),
                                  user_id=self.uid)
        self.assertEqual(rec_bad2["status"], "rejected")

        # kernel.parse_action 支持新 kind
        a = kernel.parse_action('{"action":"evolve","kind":"template","instruction":"做模板"}')
        self.assertEqual(a.args["kind"], "template")
        a = kernel.parse_action('{"action":"evolve","kind":"contract","instruction":"做契约"}')
        self.assertEqual(a.args["kind"], "contract")
        self.assertIsNone(kernel.parse_action('{"action":"evolve","kind":"badkind","instruction":"x"}'))

    def test_graph_action_parsing(self):
        a = kernel.parse_action(json.dumps({
            "action": "graph", "tool": "update_params", "node": "shot1_t2i",
            "params": {"prompt": "x"}, "reason": "改词",
        }, ensure_ascii=False))
        self.assertIsNotNone(a)
        self.assertEqual(a.name, "graph")
        self.assertEqual(a.args["tool"], "update_params")
        self.assertEqual(a.args["args"]["node"], "shot1_t2i")
        self.assertEqual(a.args["args"]["params"], {"prompt": "x"})
        self.assertNotIn("tool", a.args["args"])
        self.assertIsNone(kernel.parse_action('{"action":"graph","tool":"nope"}'))
        self.assertIsNone(kernel.parse_action('{"action":"graph"}'))
        self.assertIn("graph", json.dumps(kernel.VALID_ACTIONS))
        self.assertIn("port_type", kernel.EVOLVE_KINDS)


if __name__ == "__main__":
    unittest.main()
