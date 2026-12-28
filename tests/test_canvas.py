"""画布内核（P1）单元测试：端口、图结构校验、规则档位、契约、模板、版本与 CLI（不联网）。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from omni import auth, canvas, capabilities as C, config as cfg, store

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import register_media_components as R  # noqa: E402


def shot_graph(prompt: str = "雨夜街头") -> dict:
    """合法的两节点图：文生图 → 图生视频。"""
    return {
        "schema": 1,
        "nodes": [
            {"id": "img", "capability": "dashscope_t2i", "params": {"prompt": prompt}},
            {"id": "vid", "capability": "dashscope_i2v", "params": {"prompt": "镜头推近"}},
        ],
        "edges": [{"id": "e1", "from": ["img", "image"], "to": ["vid", "img"]}],
        "groups": [],
    }


def groups_of(graph: dict) -> dict:
    return {gr["id"]: gr for gr in graph.get("groups", [])}


def codes(val: dict, level: str | None = None) -> list[str]:
    return [f["code"] for f in val["findings"] if level is None or f["level"] == level]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omni_canvas_"))
        self._old = (cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR, cfg.CONFIG_DIR)
        cfg.DATA_DIR = self.tmp / "data"
        cfg.DB_PATH = cfg.DATA_DIR / "omni.db"
        cfg.BLOB_DIR = cfg.DATA_DIR / "blobs"
        cfg.CONFIG_DIR = self.tmp / "config"
        (cfg.CONFIG_DIR / "contracts").mkdir(parents=True, exist_ok=True)
        (cfg.CONFIG_DIR / "templates").mkdir(parents=True, exist_ok=True)
        store.init_db()
        self.uid = auth.create_user("alice", "password12")["id"]
        self.uid2 = auth.create_user("bob", "password12")["id"]
        for name, (summary, spec) in R.build_specs().items():
            C.save_capability("component", name, spec=spec, summary=summary)
        self.prompt_name = "text_screenwriter"
        C.save_capability(
            "component",
            self.prompt_name,
            spec={
                "type": "prompt",
                "template": "把主题写成分镜脚本：{{topic}}",
                "inputs": {"topic": {"required": True}},
            },
            summary="分镜脚本模板",
        )
        self.compose_only = {"schema": 1, "nodes": [
            {"id": "final", "capability": "compose_shots",
             "params": {"manifest": '{"shots":[]}', "out": "out.mp4"}}
        ], "edges": [], "groups": []}

    def tearDown(self):
        cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR, cfg.CONFIG_DIR = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_official(self, kind: str, filename: str, payload: dict) -> None:
        d = cfg.CONFIG_DIR / ("contracts" if kind == "contract" else "templates")
        (d / filename).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def contract(self, rules: list[dict], cid: str = "test_contract", version: int = 1) -> dict:
        return {"id": cid, "name": "测试契约", "version": version, "rules": rules}


class TestPorts(Base):
    def test_declared_ports(self):
        t2i = C.get_capability("component", "dashscope_t2i")
        ports = canvas.capability_ports(t2i)
        self.assertEqual([i["name"] for i in ports["inputs"]], ["prompt"])
        self.assertEqual(ports["inputs"][0]["type"], "text")
        self.assertTrue(ports["inputs"][0]["required"])
        self.assertEqual(ports["outputs"], [{"name": "image", "type": "image"}])

        compose = C.get_capability("component", "compose_shots")
        pc = canvas.capability_ports(compose)
        videos = pc["inputs"][0]
        self.assertEqual((videos["name"], videos["type"]), ("videos", "video"))
        self.assertTrue(videos["ordered"] and videos["list"] and videos["required"])
        self.assertEqual(videos["bind"], "manifest.videos")
        self.assertEqual(pc["outputs"][0], {"name": "video", "type": "video"})

    def test_derived_ports_for_undeclared_component(self):
        prompt = C.get_capability("component", self.prompt_name)
        pp = canvas.capability_ports(prompt)
        self.assertEqual(pp["inputs"], [{"name": "topic", "type": "any", "required": True,
                                         "ordered": False, "list": False, "bind": "topic"}])
        self.assertEqual(pp["outputs"], [{"name": "out", "type": "text"}])

        C.save_capability(
            "component",
            "raw_fetch",
            spec={
                "type": "http",
                "url": "http://127.0.0.1:1/x",
                "method": "POST",
                "body": {},
                "inputs": {"q": {"required": True}},
                "response": {"media_type": "image"},
            },
        )
        raw = canvas.capability_ports(C.get_capability("component", "raw_fetch"))
        self.assertEqual(raw["inputs"][0]["name"], "q")
        self.assertTrue(raw["inputs"][0]["required"])
        self.assertEqual(raw["outputs"], [{"name": "out", "type": "image"}])

    def test_normalize_ports_rejects_bad_shape(self):
        base = {"type": "prompt", "template": "hi"}
        for bad in (
            {"inputs": [{"name": "BadName", "type": "text"}]},
            {"inputs": [{"name": "a", "type": "text"}, {"name": "a", "type": "text"}]},
            {"inputs": [{"name": "a", "type": "Bad Type"}]},
            {"inputs": [{"name": "a", "type": "text", "bind": "x..y"}]},
            {"outputs": "nope"},
        ):
            with self.assertRaises(ValueError):
                C.normalize_component({**base, "ports": bad})
        spec = C.normalize_component({**base, "ports": {"inputs": [{"name": "q", "type": "text"}],
                                                        "outputs": [{"name": "out", "type": "text"}]}})
        self.assertEqual(spec["ports"]["outputs"], [{"name": "out", "type": "text"}])


class TestStructureValidation(Base):
    def val(self, graph, **kw):
        return canvas.validate_graph(graph, **kw)

    def test_valid_graph_ok(self):
        v = self.val(shot_graph())
        self.assertTrue(v["ok"], v["findings"])
        self.assertEqual(v["stats"], {"nodes": 2, "edges": 1, "groups": 0, "errors": 0, "warnings": 0})
        self.assertEqual(v["rule_snapshot"][0]["id"], "port_type_mismatch")

    def test_unknown_and_inactive_capability(self):
        g = {"nodes": [{"id": "x", "capability": "ghost", "params": {}}]}
        v = self.val(g)
        self.assertFalse(v["ok"])
        self.assertIn("structure.unknown_capability", codes(v, "error"))

        C.set_capability_status("component", "dashscope_t2i", "disabled")
        v2 = self.val(shot_graph())
        self.assertIn("structure.capability_inactive", codes(v2, "error"))

    def test_unknown_ports_and_nodes(self):
        g = shot_graph()
        g["edges"].append({"id": "e2", "from": ["img", "nope"], "to": ["vid", "nope"]})
        v = self.val(g)
        self.assertEqual(codes(v, "error").count("structure.unknown_port"), 2)

        g2 = shot_graph()
        g2["edges"].append({"id": "e3", "from": ["ghost", "out"], "to": ["vid", "prompt"]})
        self.assertIn("structure.unknown_node", codes(self.val(g2), "error"))

    def test_multiple_inputs_rejected_on_single_port(self):
        g = shot_graph()
        g["nodes"].append({"id": "img2", "capability": "dashscope_t2i", "params": {"prompt": "另一张"}})
        g["edges"].append({"id": "e2", "from": ["img2", "image"], "to": ["vid", "img"]})
        v = self.val(g)
        self.assertIn("structure.multiple_inputs", codes(v, "error"))

    def test_ordered_port_slots(self):
        g = shot_graph()
        g["nodes"].append({"id": "img2", "capability": "dashscope_t2i", "params": {"prompt": "第二张"}})
        g["nodes"].append({"id": "vid2", "capability": "dashscope_i2v", "params": {"prompt": "横移"}})
        g["nodes"].append({"id": "final", "capability": "compose_shots",
                           "params": {"out": "out.mp4", "ffmpeg": "ffmpeg"}})
        g["edges"].append({"id": "e2", "from": ["img2", "image"], "to": ["vid2", "img"]})
        g["edges"].append({"id": "e3", "from": ["vid", "video"], "to": ["final", "videos"], "slot": 0})
        g["edges"].append({"id": "e4", "from": ["vid2", "video"], "to": ["final", "videos"], "slot": 1})
        v = self.val(g)
        self.assertTrue(v["ok"], v["findings"])

        g["edges"][-1]["slot"] = 0
        v2 = self.val(g)
        self.assertIn("structure.duplicate_slot", codes(v2, "error"))

    def test_required_param_and_edge_satisfaction(self):
        g = {"nodes": [{"id": "img", "capability": "dashscope_t2i", "params": {}}]}
        v = self.val(g)
        self.assertIn("structure.missing_param", codes(v, "error"))

        g2 = shot_graph()
        del g2["nodes"][1]["params"]["prompt"]
        g2["nodes"][1]["params"]["img"] = "ignored"  # 由入边满足 img，缺 prompt 仍应报错
        v2 = self.val(g2)
        msgs = [f["message"] for f in v2["findings"] if f["code"] == "structure.missing_param"]
        self.assertEqual(len(msgs), 1)
        self.assertIn("prompt", msgs[0])

    def test_group_params_satisfy_required(self):
        g = {
            "nodes": [
                {"id": "img", "capability": "dashscope_t2i", "params": {"prompt": "城市"}, "group": "g1"},
                {"id": "vid", "capability": "dashscope_i2v", "params": {"prompt": "$group.motion"}, "group": "g1"},
            ],
            "edges": [{"id": "e1", "from": ["img", "image"], "to": ["vid", "img"]}],
            "groups": [{"id": "g1", "params": {"motion": "推近"}}],
        }
        v = self.val(g)
        self.assertTrue(v["ok"], v["findings"])

        g["groups"][0]["params"] = {}
        v2 = self.val(g)
        self.assertIn("structure.unresolved_group_ref", codes(v2, "error"))
        self.assertIn("structure.missing_param", codes(v2, "error"))

        g["groups"][0]["params"] = {"motion": "推近"}
        g["nodes"][1]["group"] = "ghost"
        v3 = self.val(g)
        self.assertIn("structure.unknown_group", codes(v3, "error"))

    def test_group_parent_cycle(self):
        g = {"nodes": [], "edges": [], "groups": [
            {"id": "g1", "params": {}, "parent": "g2"},
            {"id": "g2", "params": {}, "parent": "g1"},
        ]}
        self.assertIn("structure.group_cycle", codes(self.val(g), "error"))

    def test_cycle_detected(self):
        g = shot_graph()
        g["edges"].append({"id": "e2", "from": ["vid", "video"], "to": ["img", "prompt"]})
        v = self.val(g)
        self.assertIn("structure.cycle", codes(v, "error"))
        msg = [f["message"] for f in v["findings"] if f["code"] == "structure.cycle"][0]
        self.assertIn("→", msg)

    def test_placeholders_modes(self):
        g = {"nodes": [{"id": "img", "capability": "dashscope_t2i", "params": {"prompt": "$param.topic"}}],
             "edges": [], "groups": []}
        self.assertIn("structure.unresolved_param", codes(self.val(g), "error"))
        self.assertTrue(self.val(g, template_params={"topic"})["ok"])
        self.assertIn("structure.undeclared_param", codes(self.val(g, template_params={"other"}), "error"))
        # 文本内联占位符同样检查
        g["nodes"][0]["params"]["prompt"] = "画一个 $param.topic"
        self.assertIn("structure.undeclared_param", codes(self.val(g, template_params={"other"}), "error"))

    def test_asset_ownership(self):
        aid = store.put_asset(b"img-bytes", type="image", source="test", state="原始", user_id=self.uid)
        g = {"nodes": [{"id": "vid", "capability": "dashscope_i2v",
                        "params": {"img": aid, "prompt": "推近"}}], "edges": [], "groups": []}
        self.assertTrue(self.val(g, owner_id=self.uid)["ok"])
        self.assertIn("structure.asset_forbidden", codes(self.val(g, owner_id=self.uid2), "error"))
        g["nodes"][0]["params"]["img"] = "a_missing"
        self.assertIn("structure.asset_missing", codes(self.val(g, owner_id=self.uid), "error"))
        # 通过组参数引用资产
        g2 = {"nodes": [{"id": "vid", "capability": "dashscope_i2v", "group": "g1",
                         "params": {"img": "$group.cover", "prompt": "推近"}}],
              "edges": [], "groups": [{"id": "g1", "params": {"cover": aid}}]}
        self.assertTrue(self.val(g2, owner_id=self.uid)["ok"])
        self.assertIn("structure.asset_forbidden", codes(self.val(g2, owner_id=self.uid2), "error"))

    def test_default_rules_warn_only(self):
        g = shot_graph()
        g["nodes"][0]["params"]["bogus"] = 1
        g["nodes"][0]["capability_version"] = 99
        g["nodes"].append({"id": "voice", "capability": "dashscope_tts", "params": {"voice": "Cherry"}})
        g["edges"].append({"id": "e2", "from": ["img", "image"], "to": ["voice", "text"]})
        v = self.val(g)
        self.assertTrue(v["ok"], v["findings"])  # 默认都只是提示
        c = codes(v, "warn")
        self.assertIn("rule.port_type", c)
        self.assertIn("rule.unknown_param", c)
        self.assertIn("rule.version_drift", c)
        self.assertEqual(codes(v, "error"), [])


class TestContracts(Base):
    def test_contract_override_levels(self):
        g = shot_graph()
        g["edges"].append({"id": "e2", "from": ["img", "image"], "to": ["img", "prompt"]})  # 自环也会报 cycle
        c = self.contract([{"id": "port_type_mismatch", "check": "port_type", "level": "error"}])
        v = canvas.validate_graph(g, contract=c)
        self.assertIn("rule.port_type", codes(v, "error"))

        c_off = self.contract([{"id": "port_type_mismatch", "check": "port_type", "level": "off"}])
        v2 = canvas.validate_graph(shot_graph(), contract=c_off)
        self.assertEqual(v2["rule_snapshot"][0]["check"], "unknown_param")  # port_type 被关闭
        self.assertNotIn("port_type_mismatch", [r["id"] for r in v2["rule_snapshot"]])

    def test_contract_builtin_checks(self):
        # 白名单
        c = self.contract([{"id": "wl", "check": "capability_whitelist", "level": "error",
                            "params": {"allow": ["dashscope_t2i"]}}])
        v = canvas.validate_graph(shot_graph(), contract=c)
        self.assertIn("rule.capability_whitelist", codes(v, "error"))
        # 按 type 白名单（prompt）
        g = {"nodes": [{"id": "s", "capability": self.prompt_name, "params": {"topic": "x"}}], "edges": [], "groups": []}
        c2 = self.contract([{"id": "wl", "check": "capability_whitelist", "level": "error",
                             "params": {"allow_types": ["prompt"]}}])
        self.assertTrue(canvas.validate_graph(g, contract=c2)["ok"])

        # no_command
        c3 = self.contract([{"id": "nc", "check": "no_command", "level": "error"}])
        self.assertIn("rule.no_command", codes(canvas.validate_graph(self.compose_only, contract=c3), "error"))

        # output_type_present
        c4 = self.contract([{"id": "out", "check": "output_type_present", "level": "warn",
                             "params": {"types": ["video"], "terminal": True}}])
        self.assertTrue(canvas.validate_graph(shot_graph(), contract=c4)["ok"])
        self.assertNotIn("rule.output_type_present", codes(canvas.validate_graph(shot_graph(), contract=c4)))
        only_img = {"nodes": [{"id": "img", "capability": "dashscope_t2i", "params": {"prompt": "x"}}],
                    "edges": [], "groups": []}
        self.assertIn("rule.output_type_present", codes(canvas.validate_graph(only_img, contract=c4), "warn"))

        # max_nodes
        c5 = self.contract([{"id": "mx", "check": "max_nodes", "level": "error", "params": {"max": 1}}])
        self.assertIn("rule.max_nodes", codes(canvas.validate_graph(shot_graph(), contract=c5), "error"))

    def test_contract_bad_or_missing(self):
        with self.assertRaises(canvas.CanvasError):
            canvas.normalize_contract({"id": "x", "rules": [{"check": "no_such_check"}]})
        with self.assertRaises(canvas.CanvasError):
            canvas.normalize_contract({"id": "x", "rules": [{"check": "max_nodes", "level": "fatal"}]})
        v = canvas.validate_graph(shot_graph(), contract="ghost_contract")
        self.assertFalse(v["ok"])
        self.assertIn("structure.contract_missing", codes(v, "error"))

    def test_official_contract_file_and_db_versions(self):
        self.write_official("contract", "video_canvas.json", {
            "id": "video_canvas", "name": "示例", "version": 1,
            "rules": [{"id": "port_type_mismatch", "check": "port_type", "level": "error"}],
        })
        c = canvas.load_contract("video_canvas")
        self.assertEqual((c["id"], c["version"]), ("video_canvas", 1))
        listed = canvas.list_contracts()
        self.assertIn("video_canvas", [x["id"] for x in listed])
        self.assertEqual([x["source"] for x in listed if x["id"] == "video_canvas"], ["official"])

        c1 = canvas.save_contract({"id": "team_strict", "name": "团队严格",
                                   "rules": [{"id": "mx", "check": "max_nodes", "level": "error", "params": {"max": 1}}]})
        self.assertEqual(c1["version"], 1)
        # 画布创建时 pin 住契约 v1
        cv = canvas.new_canvas(self.uid, "契约绑定", shot_graph(), contract_id="team_strict")
        self.assertEqual(cv["contract_version"], 1)
        c2 = canvas.save_contract({"id": "team_strict", "name": "团队严格",
                                   "rules": [{"id": "mx", "check": "max_nodes", "level": "warn", "params": {"max": 1}}]})
        self.assertEqual(c2["version"], 2)
        self.assertEqual(canvas.load_contract("team_strict")["version"], 2)
        self.assertEqual(canvas.load_contract("team_strict", version=1)["version"], 1)
        # v2 改成 warn 后，已绑定 v1 的画布仍按 error 判定
        self.assertFalse(cv["validation"]["ok"])
        self.assertEqual(
            [f["level"] for f in canvas.canvas_validation(cv["id"], owner_id=self.uid)["findings"]
             if f["code"] == "rule.max_nodes"], ["error"]
        )


class TestCanvasStore(Base):
    def setUp(self):
        super().setUp()
        self.write_official("contract", "video_canvas.json", {
            "id": "video_canvas", "name": "示例", "version": 1,
            "rules": [
                {"id": "port_type_mismatch", "check": "port_type", "level": "error"},
                {"id": "whitelist", "check": "capability_whitelist", "level": "error",
                 "params": {"allow": ["dashscope_t2i", "dashscope_i2v", "dashscope_tts", "compose_shots"],
                            "allow_types": ["prompt"]}},
            ],
        })

    def test_new_get_list_ownership(self):
        cv = canvas.new_canvas(self.uid, "竖屏短剧", shot_graph(), contract_id="video_canvas")
        self.assertTrue(cv["id"].startswith("cv_"))
        self.assertEqual(cv["version"], 1)
        self.assertEqual(cv["owner_id"], self.uid)
        self.assertEqual((cv["contract_id"], cv["contract_version"]), ("video_canvas", 1))
        self.assertTrue(cv["validation"]["ok"])
        self.assertIn("rule_snapshot", cv["validation"])

        self.assertEqual([x["id"] for x in canvas.list_canvases(self.uid)], [cv["id"]])
        self.assertEqual(canvas.list_canvases(self.uid2), [])
        with self.assertRaises(canvas.CanvasNotFound):
            canvas.get_canvas(cv["id"], self.uid2)
        got = canvas.get_canvas(cv["id"], self.uid, version=1)
        self.assertEqual(got["graph"], canvas._norm_graph(shot_graph()))

    def test_versions_noop_conflict_and_rollback(self):
        cv = canvas.new_canvas(self.uid, "版本测试", shot_graph())
        cid = cv["id"]
        g2 = shot_graph("白天的街道")

        cv2 = canvas.update_graph(cid, self.uid, g2, expected_version=1, note="改提示词")
        self.assertEqual(cv2["version"], 2)
        # 内容不变不产生新版本
        cv2b = canvas.update_graph(cid, self.uid, g2, expected_version=2)
        self.assertEqual(cv2b["version"], 2)
        # 乐观并发冲突
        with self.assertRaises(canvas.VersionConflict):
            canvas.update_graph(cid, self.uid, shot_graph("x"), expected_version=1)
        # 回滚生成新版本，历史保留
        cv3 = canvas.rollback(cid, self.uid, 1)
        self.assertEqual(cv3["version"], 3)
        self.assertEqual(cv3["graph"]["nodes"][0]["params"]["prompt"], "雨夜街头")
        vs = canvas.versions(cid, self.uid)
        self.assertEqual([v["version"] for v in vs], [3, 2, 1])
        self.assertEqual(vs[0]["source"], "rollback")
        canvas.label_version(cid, self.uid, 3, "成片 v1")
        self.assertEqual(canvas.versions(cid, self.uid)[0]["label"], "成片 v1")
        # 按版本读取旧快照
        old = canvas.get_canvas(cid, self.uid, version=2)
        self.assertEqual(old["graph"]["nodes"][0]["params"]["prompt"], "白天的街道")
        self.assertEqual(old["current_version"], 3)

    def test_draft_allowed_but_require_valid_blocks(self):
        bad = {"nodes": [{"id": "img", "capability": "dashscope_t2i", "params": {}}], "edges": [], "groups": []}
        cv = canvas.new_canvas(self.uid, "草稿", bad)
        self.assertFalse(cv["validation"]["ok"])
        self.assertEqual(cv["version"], 1)
        cv2 = canvas.update_graph(cv["id"], self.uid, shot_graph())
        self.assertEqual(cv2["version"], 2)
        self.assertTrue(cv2["validation"]["ok"])
        with self.assertRaises(canvas.CanvasError):
            canvas.new_canvas(self.uid, "强制", bad, require_valid=True)
        self.assertEqual(len(canvas.list_canvases(self.uid)), 1)

    def test_update_validation_uses_bound_contract(self):
        C.save_capability("component", "shell_tool",
                          spec={"type": "command", "command": "echo", "args": ["hi"]}, summary="命令")
        cv = canvas.new_canvas(self.uid, "契约", shot_graph(), contract_id="video_canvas")
        g = shot_graph()
        g["nodes"].append({"id": "sh", "capability": "shell_tool", "params": {}})
        cv2 = canvas.update_graph(cv["id"], self.uid, g)
        self.assertFalse(cv2["validation"]["ok"])
        self.assertIn("rule.capability_whitelist", codes(cv2["validation"], "error"))

    def test_events_and_delete(self):
        cv = canvas.new_canvas(self.uid, "事件", shot_graph())
        canvas.update_graph(cv["id"], self.uid, shot_graph("改过"))
        ev = canvas.list_events(cv["id"], self.uid)
        self.assertEqual([e["kind"] for e in ev][:2], ["save", "create"])
        self.assertTrue(canvas.delete_canvas(cv["id"], self.uid))
        with self.assertRaises(canvas.CanvasNotFound):
            canvas.get_canvas(cv["id"], self.uid)
        self.assertEqual(canvas.list_canvases(self.uid), [])


class TestTemplates(Base):
    def test_official_template_validate_instantiate(self):
        raw = json.loads((ROOT / "config" / "templates" / "short_drama_two_shots.json").read_text(encoding="utf-8"))
        self.write_official("template", "short_drama_two_shots.json", raw)
        res = canvas.validate_template(raw)
        self.assertTrue(res["ok"], res["findings"])
        self.assertEqual(res["stats"]["nodes"], 6)
        self.assertEqual(res["capabilities"], ["compose_shots", "dashscope_i2v", "dashscope_t2i", "dashscope_tts"])

        tpl = canvas.get_template("short_drama_two_shots")
        self.assertEqual((tpl["scope"], tpl["kind"], tpl["version"]), ("official", "full", 1))
        listed = canvas.list_templates(owner_id=self.uid)
        self.assertIn("short_drama_two_shots", [t["id"] for t in listed])

        out = canvas.instantiate_template("short_drama_two_shots", {
            "shot1_prompt": "雨夜街头", "shot2_prompt": "霓虹倒影", "narration": "城市醒了", "filename": "ep1.mp4",
        })
        self.assertTrue(out["validation"]["ok"], out["validation"]["findings"])
        g = out["graph"]
        nodes = {n["id"]: n for n in g["nodes"]}
        self.assertEqual(nodes["shot1_t2i"]["params"]["prompt"], "雨夜街头")
        self.assertEqual(nodes["shot1_i2v"]["params"]["prompt"], "$group.motion")  # 组引用保留到运行时
        self.assertEqual(groups_of(g)["g_shot1"]["params"]["motion"], "镜头缓慢推近")  # 组参数已绑定默认值
        self.assertEqual(nodes["final"]["params"]["out"], "data/workspace/output/ep1.mp4")
        slots = sorted(e["slot"] for e in g["edges"] if e["to"][1] == "videos")
        self.assertEqual(slots, [0, 1])

        with self.assertRaises(canvas.CanvasError):
            canvas.instantiate_template("short_drama_two_shots", {"shot1_prompt": "x", "shot2_prompt": "y"})
        with self.assertRaises(canvas.CanvasError):
            canvas.instantiate_template("short_drama_two_shots", {"nope": 1})

    def test_bind_preserves_types(self):
        tpl = {
            "name": "类型保持", "kind": "fragment",
            "params_schema": [
                {"name": "seed", "type": "json", "default": 7},
                {"name": "ep", "type": "text", "default": 2},
            ],
            "graph": {"nodes": [{"id": "img", "capability": "dashscope_t2i",
                                 "params": {"prompt": "第$param.ep集", "seed": "$param.seed"}}]},
        }
        res = canvas.instantiate_template(tpl, {})
        params = res["graph"]["nodes"][0]["params"]
        self.assertEqual(params["seed"], 7)
        self.assertIsInstance(params["seed"], int)
        self.assertEqual(params["prompt"], "第2集")
        self.assertTrue(res["validation"]["ok"], res["validation"]["findings"])

    def test_template_validation_errors(self):
        bad = {"name": "坏模板", "graph": {"nodes": [{"id": "img", "capability": "dashscope_t2i",
                                                     "params": {"prompt": "$param.missing"}}]}}
        res = canvas.validate_template(bad)
        self.assertFalse(res["ok"])
        self.assertIn("structure.undeclared_param", codes(res, "error"))

        unused = {"name": "未用参数", "params_schema": [{"name": "unused", "default": 1}],
                  "graph": shot_graph()}
        res2 = canvas.validate_template(unused)
        self.assertTrue(res2["ok"])
        self.assertIn("template.unused_param", codes(res2, "warn"))

        self.assertEqual(canvas.validate_template("not a dict")["findings"][0]["code"], "template.format")
        self.assertEqual(canvas.validate_template({"graph": {}})["findings"][0]["code"], "template.format")
        with self.assertRaises(canvas.CanvasError):
            canvas.normalize_template_payload({"name": "x", "params_schema": [
                {"name": "a"}, {"name": "a"}]})

    def test_save_versioning_scope_and_command_guard(self):
        t = canvas.save_template("我的两镜", "full", owner_id=self.uid, graph=shot_graph())
        self.assertEqual(t["version"], 1)
        t2 = canvas.save_template("我的两镜", "full", owner_id=self.uid, graph=shot_graph("新版"))
        self.assertEqual((t2["id"], t2["version"]), (t["id"], 2))
        self.assertEqual(canvas.get_template("我的两镜", owner_id=self.uid)["version"], 2)
        self.assertIsNone(canvas.get_template("我的两镜", owner_id=self.uid2))
        self.assertEqual([x["id"] for x in canvas.list_templates(owner_id=self.uid, scope="personal")], [t["id"]])
        self.assertEqual(canvas.list_templates(owner_id=self.uid2, scope="personal"), [])

        # 含命令类能力的模板不能进团队库，除非管理员显式确认
        cmd_tpl = {
            "name": "命令模板", "kind": "fragment",
            "params_schema": [{"name": "manifest", "required": True}],
            "graph": {"nodes": [{"id": "final", "capability": "compose_shots",
                                 "params": {"manifest": "$param.manifest", "out": "out.mp4"}}]},
        }
        with self.assertRaises(canvas.CanvasError):
            canvas.save_template("命令模板", "fragment", scope="team", owner_id=self.uid,
                                 graph=cmd_tpl["graph"], params_schema=cmd_tpl["params_schema"])
        t3 = canvas.save_template("命令模板", "fragment", scope="team", owner_id=self.uid,
                                  graph=cmd_tpl["graph"], params_schema=cmd_tpl["params_schema"], allow_command=True)
        self.assertEqual(t3["scope"], "team")
        self.assertIn(t3["id"], [x["id"] for x in canvas.list_templates(owner_id=self.uid2, scope="team")])

    def test_save_template_assets_follow_owner(self):
        aid = store.put_asset(b"img", type="image", source="test", state="原始", user_id=self.uid)
        graph = {"nodes": [{"id": "vid", "capability": "dashscope_i2v",
                            "params": {"img": aid, "prompt": "推近"}}], "edges": [], "groups": []}
        with self.assertRaises(canvas.CanvasError):
            canvas.save_template("别人的素材", owner_id=self.uid2, graph=graph)
        t = canvas.save_template("我的素材", owner_id=self.uid, graph=graph)
        self.assertEqual(t["version"], 1)

    def test_create_from_template_and_invalid_binding(self):
        raw = json.loads((ROOT / "config" / "templates" / "short_drama_two_shots.json").read_text(encoding="utf-8"))
        self.write_official("template", "short_drama_two_shots.json", raw)
        self.write_official("contract", "video_canvas.json",
                            json.loads((ROOT / "config" / "contracts" / "video_canvas.json").read_text(encoding="utf-8")))
        cv = canvas.create_from_template(
            "short_drama_two_shots",
            {"shot1_prompt": "雨夜街头", "shot2_prompt": "霓虹倒影", "narration": "城市醒了"},
            owner_id=self.uid,
            contract_id="video_canvas",
        )
        self.assertEqual((cv["template_id"], cv["template_version"]), ("short_drama_two_shots", 1))
        self.assertEqual(cv["owner_id"], self.uid)
        self.assertTrue(cv["validation"]["ok"], cv["validation"]["findings"])
        self.assertEqual(cv["validation"]["contract"]["id"], "video_canvas")

        # 绑定到不存在的素材：实例化校验失败，create_from_template 拒绝
        tpl = canvas.save_template(
            "素材占位", owner_id=self.uid,
            params_schema=[{"name": "cover", "type": "asset", "required": True}],
            graph={"nodes": [{"id": "vid", "capability": "dashscope_i2v",
                              "params": {"img": "$param.cover", "prompt": "推近"}}]},
        )
        res = canvas.instantiate_template(tpl["id"], {"cover": "a_missing"}, owner_id=self.uid)
        self.assertFalse(res["validation"]["ok"])
        self.assertIn("structure.asset_missing", codes(res["validation"], "error"))
        with self.assertRaises(canvas.CanvasError):
            canvas.create_from_template(tpl["id"], {"cover": "a_missing"}, owner_id=self.uid)

    def test_all_official_templates_valid_and_instantiable(self):
        samples = {
            "short_drama_two_shots": {"shot1_prompt": "雨夜街头", "shot2_prompt": "霓虹倒影", "narration": "城市醒了"},
            "single_shot_i2v": {"prompt": "雨夜街头"},
            "poster_t2i": {"prompt": "新品发布海报"},
            "narration_single_shot": {"prompt": "桌前讲解", "narration": "大家好"},
            "voice_clip": {"text": "大家好"},
        }
        files = sorted((ROOT / "config" / "templates").glob("*.json"))
        self.assertEqual({p.stem for p in files}, set(samples))
        for p in files:
            raw = json.loads(p.read_text(encoding="utf-8"))
            self.write_official("template", p.name, raw)
            res = canvas.validate_template(raw)
            self.assertTrue(res["ok"], f"{p.stem}: {res['findings']}")
            self.assertEqual(res["stats"]["errors"], 0, p.stem)
            self.assertEqual(res["stats"]["warnings"], 0, f"{p.stem}: {res['findings']}")
            out = canvas.instantiate_template(p.stem, samples[p.stem])
            self.assertTrue(out["validation"]["ok"], f"{p.stem}: {out['validation']['findings']}")
            g = out["graph"]
            self.assertNotIn("$param.", json.dumps(g, ensure_ascii=False), p.stem)
            # 模板声明的输出端口类型应与图中未被消费的终端节点输出一致
            used = {tuple(e["from"]) for e in g["edges"]}
            term = set()
            for n in g["nodes"]:
                cap = C.get_capability("component", n["capability"])
                for o in canvas.capability_ports(cap)["outputs"]:
                    if (n["id"], o["name"]) not in used:
                        term.add(o["type"])
            self.assertEqual({o["type"] for o in raw["ports"]["outputs"]}, term, p.stem)

        official = [t["id"] for t in canvas.list_templates(owner_id=self.uid, scope="official")]
        self.assertEqual(set(official), set(samples))

        # 抽查关键参数绑定与模型参数
        poster = canvas.instantiate_template("poster_t2i", {"prompt": "海报", "size": "1024*1024", "seed": 7})["graph"]
        pnode = poster["nodes"][0]
        self.assertEqual(pnode["params"]["seed"], 7)
        self.assertIsInstance(pnode["params"]["seed"], int)
        self.assertEqual(pnode["params"]["size"], "1024*1024")
        self.assertEqual(pnode["params"]["model"], "qwen-image-2.0")
        self.assertEqual(pnode["params"]["filename"], "poster.png")

        shot = canvas.instantiate_template(
            "single_shot_i2v", {"prompt": "雨", "video_model": "wan2.2-i2v-plus", "resolution": "720P"}
        )["graph"]
        sn = {n["id"]: n for n in shot["nodes"]}
        self.assertEqual(sn["shot_i2v"]["params"]["model"], "wan2.2-i2v-plus")
        self.assertEqual(sn["shot_i2v"]["params"]["resolution"], "720P")
        self.assertEqual(sn["shot_t2i"]["params"]["model"], "qwen-image-2.0")

        nar = canvas.instantiate_template(
            "narration_single_shot",
            {"prompt": "讲解", "narration": "正文", "filename": "ep1.mp4", "voice": "Ethan"},
        )["graph"]
        nn = {n["id"]: n for n in nar["nodes"]}
        self.assertEqual(nn["final"]["params"]["out"], "data/workspace/output/ep1.mp4")
        self.assertEqual(nn["voice"]["params"]["voice"], "Ethan")
        self.assertEqual(nn["voice"]["params"]["text"], "正文")
        self.assertEqual(sorted(e["slot"] for e in nar["edges"] if e["to"][1] == "videos"), [0])
        self.assertEqual(sorted(e["slot"] for e in nar["edges"] if e["to"][1] == "audios"), [0])

        clip = canvas.get_template("voice_clip")
        self.assertEqual((clip["scope"], clip["kind"]), ("official", "fragment"))
        self.assertEqual([o["type"] for o in clip["ports"]["outputs"]], ["audio"])


class TestCanvasCLI(Base):
    def setUp(self):
        super().setUp()
        # 子进程共享同一临时数据目录与配置目录
        for sub in ("contracts", "templates"):
            (cfg.CONFIG_DIR / sub).mkdir(parents=True, exist_ok=True)
            for p in (ROOT / "config" / sub).glob("*.json"):
                shutil.copy(p, cfg.CONFIG_DIR / sub / p.name)
        self.env = dict(os.environ)
        self.env["OMNI_DATA_DIR"] = str(cfg.DATA_DIR)
        self.env["OMNI_CONFIG_DIR"] = str(cfg.CONFIG_DIR)
        self.env["PYTHONIOENCODING"] = "utf-8"

    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "omni", *args], cwd=str(ROOT), env=self.env,
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )

    def test_canvas_cli_flow(self):
        ok_file = self.tmp / "ok.json"
        ok_file.write_text(json.dumps(shot_graph(), ensure_ascii=False), encoding="utf-8")
        bad_file = self.tmp / "bad.json"
        bad_file.write_text(json.dumps({"nodes": [{"id": "img", "capability": "dashscope_t2i",
                                                    "params": {}}]}), encoding="utf-8")

        r = self.run_cli("canvas", "new", "--title", "CLI 短剧", "--owner", "alice",
                         "--graph", str(ok_file), "--contract", "video_canvas")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("校验：通过", r.stdout)
        cid = r.stdout.split()[1]

        r = self.run_cli("canvas", "show", cid, "--owner", "alice", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        shown = json.loads(r.stdout)
        self.assertEqual(shown["title"], "CLI 短剧")
        self.assertTrue(shown["validation"]["ok"])

        r = self.run_cli("canvas", "validate", "--graph", str(bad_file), "--owner", "alice")
        self.assertEqual(r.returncode, 1)
        self.assertIn("structure.missing_param", r.stdout)

        r = self.run_cli("canvas", "set", cid, "--graph", str(bad_file), "--owner", "alice")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("v2", r.stdout.splitlines()[0])
        r = self.run_cli("canvas", "validate", cid, "--owner", "alice")
        self.assertEqual(r.returncode, 1)

        r = self.run_cli("canvas", "versions", cid, "--owner", "alice")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("v2", r.stdout)
        self.assertIn("v1", r.stdout)

        r = self.run_cli("canvas", "rollback", cid, "1", "--owner", "alice")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("v3", r.stdout.splitlines()[0])
        self.assertIn("校验：通过", r.stdout)

        r = self.run_cli("canvas", "label", cid, "3", "成片v1", "--owner", "alice")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_cli("canvas", "versions", cid, "--owner", "alice")
        self.assertIn("[成片v1]", r.stdout)

        r = self.run_cli("canvas", "show", cid, "--owner", "bob")
        self.assertEqual(r.returncode, 1)
        self.assertIn("失败", r.stderr)

    def test_template_cli_flow(self):
        tpl_file = str(ROOT / "config" / "templates" / "short_drama_two_shots.json")
        r = self.run_cli("template", "validate", tpl_file)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("模板校验：通过", r.stdout)

        r = self.run_cli("template", "save", tpl_file, "--owner", "alice")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("[personal/full]", r.stdout)

        r = self.run_cli("template", "list", "--owner", "alice")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("short_drama_two_shots", r.stdout)
        self.assertIn("personal", r.stdout)

        r = self.run_cli("canvas", "new", "--owner", "alice", "--template",
                         "竖屏两镜示例（文生图 → 图生视频 → 配音 → 成片）",
                         "--param", "shot1_prompt=雨夜街头", "--param", "shot2_prompt=霓虹倒影",
                         "--param", "narration=城市醒了", "--contract", "video_canvas")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("校验：通过", r.stdout)
        self.assertEqual(len(canvas.list_canvases(self.uid)), 1)

        r = self.run_cli("canvas", "new", "--owner", "alice", "--template", "short_drama_two_shots",
                         "--param", "shot1_prompt=only one")
        self.assertEqual(r.returncode, 1)
        self.assertIn("缺少模板参数", r.stderr)


if __name__ == "__main__":
    unittest.main()
