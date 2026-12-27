"""节点式画布（DAG 图文档）：图模型、结构校验、数据驱动规则、契约、模板与版本。

设计见 docs/画布与模板库设计.md。内核只放与领域无关的机制：

- 图文档：节点（引用一个能力并填参数）、按类型着色的连线、节点组；
  有序输入端口上的连线用 ``slot`` 表示槽位顺序。
- 结构校验：无环、引用完整、必填参数已由字面值 / 组参数 / 入边满足、资产归属。
- 约定规则：规则是数据（契约 JSON 或库表），按 ``level = error / warn / off`` 生效。
- 版本快照：每次保存生成不可变版本；回滚生成新版本。
- 模板：整片 / 子图模板，``$param.<name>`` 占位符在实例化时绑定。
"""
from __future__ import annotations

import copy
import json
import re
import uuid
from collections import deque
from datetime import datetime
from typing import Any, Iterator

from omni import config as cfg
from omni import store

GRAPH_SCHEMA = 1
LEVELS = ("error", "warn", "off")
TEMPLATE_KINDS = ("full", "fragment")
TEMPLATE_SCOPES = ("official", "personal", "team")

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_PARAM_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,39}$")
_PORT_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_PORT_BIND_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")
_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_PLACEHOLDER_RE = re.compile(r"\$param\.([A-Za-z_][A-Za-z0-9_]*)")
_GROUP_REF_RE = re.compile(r"\$group\.([A-Za-z_][A-Za-z0-9_]*)")

_EMPTY_GRAPH = {"schema": GRAPH_SCHEMA, "nodes": [], "edges": [], "groups": []}


class CanvasError(ValueError):
    """画布相关错误（格式、契约、模板、版本冲突等）。"""


class CanvasNotFound(CanvasError):
    """画布不存在或不属于当前用户。"""


class VersionConflict(CanvasError):
    """乐观并发冲突：提交的 base_version 不是当前版本。"""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS canvases (
  id TEXT PRIMARY KEY,
  owner_id INTEGER NOT NULL DEFAULT 0,
  title TEXT NOT NULL DEFAULT '',
  contract_id TEXT NOT NULL DEFAULT '',
  contract_version INTEGER,
  template_id TEXT NOT NULL DEFAULT '',
  template_version INTEGER,
  graph_json TEXT NOT NULL DEFAULT '{"schema":1,"nodes":[],"edges":[],"groups":[]}',
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_canvases_owner ON canvases(owner_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS canvas_versions (
  canvas_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  graph_json TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT 'human',
  rule_snapshot TEXT NOT NULL DEFAULT '[]',
  label TEXT NOT NULL DEFAULT '',
  created_by INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  PRIMARY KEY (canvas_id, version)
);

CREATE TABLE IF NOT EXISTS canvas_events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  canvas_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  kind TEXT NOT NULL,
  payload_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_canvas_events ON canvas_events(canvas_id, seq);

CREATE TABLE IF NOT EXISTS node_runs (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  canvas_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  run_id TEXT NOT NULL,
  node_id TEXT NOT NULL,
  status TEXT NOT NULL,
  cache_hit INTEGER NOT NULL DEFAULT 0,
  inputs_hash TEXT NOT NULL DEFAULT '',
  asset_ids TEXT NOT NULL DEFAULT '[]',
  usage_json TEXT NOT NULL DEFAULT '{}',
  error TEXT NOT NULL DEFAULT '',
  started_at TEXT,
  finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_node_runs_run ON node_runs(run_id);
CREATE INDEX IF NOT EXISTS idx_node_runs_canvas ON node_runs(canvas_id, seq DESC);

CREATE TABLE IF NOT EXISTS templates (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  scope TEXT NOT NULL,
  owner_id INTEGER NOT NULL DEFAULT 0,
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  latest_version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(kind, scope, owner_id, name)
);

CREATE TABLE IF NOT EXISTS template_versions (
  template_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  graph_json TEXT NOT NULL,
  params_schema TEXT NOT NULL DEFAULT '[]',
  ports_json TEXT NOT NULL DEFAULT '{}',
  capabilities_json TEXT NOT NULL DEFAULT '[]',
  note TEXT NOT NULL DEFAULT '',
  created_by INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  PRIMARY KEY (template_id, version)
);

CREATE TABLE IF NOT EXISTS contracts (
  id TEXT NOT NULL,
  name TEXT NOT NULL DEFAULT '',
  version INTEGER NOT NULL DEFAULT 1,
  scope TEXT NOT NULL DEFAULT 'team',
  payload_json TEXT NOT NULL DEFAULT '{}',
  created_by INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  PRIMARY KEY (id, version)
);
"""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def ensure_schema(conn) -> None:
    conn.executescript(_SCHEMA)


# ---------------------------------------------------------------- 图模型规范化


def _iter_strings(obj: Any) -> Iterator[str]:
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _iter_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _iter_strings(v)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _norm_pos(raw: Any) -> dict | None:
    if raw in (None, ""):
        return None
    if not isinstance(raw, dict):
        raise CanvasError("pos 须为 {x, y} 对象")
    out: dict[str, float] = {}
    for k in ("x", "y"):
        v = raw.get(k)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise CanvasError("pos.x / pos.y 须为数字")
        out[k] = v
    return out


def _norm_params(raw: Any) -> dict:
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict):
        raise CanvasError("params 须为对象")
    try:
        json.dumps(raw, ensure_ascii=False)
    except (TypeError, ValueError):
        raise CanvasError("params 须可序列化为 JSON")
    return copy.deepcopy(raw)


def _norm_graph(raw: Any) -> dict:
    """把任意输入收敛为规范的图 JSON；格式错误抛 CanvasError。"""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise CanvasError("图文档须为 JSON 对象")
    schema = raw.get("schema", GRAPH_SCHEMA)
    if schema != GRAPH_SCHEMA:
        raise CanvasError(f"不支持的图 schema 版本: {schema!r}")

    nodes_raw = raw.get("nodes") or []
    edges_raw = raw.get("edges") or []
    groups_raw = raw.get("groups") or []
    if not isinstance(nodes_raw, list) or not isinstance(edges_raw, list) or not isinstance(groups_raw, list):
        raise CanvasError("nodes / edges / groups 须为列表")

    nodes: list[dict] = []
    seen_nodes: set[str] = set()
    for n in nodes_raw:
        if not isinstance(n, dict):
            raise CanvasError("节点须为对象")
        nid = str(n.get("id") or "").strip()
        if not _ID_RE.match(nid):
            raise CanvasError(f"节点 id 非法: {nid!r}")
        if nid in seen_nodes:
            raise CanvasError(f"节点 id 重复: {nid}")
        seen_nodes.add(nid)
        cap = str(n.get("capability") or "").strip()
        if not cap:
            raise CanvasError(f"节点 {nid} 缺少 capability")
        item: dict[str, Any] = {
            "id": nid,
            "title": str(n.get("title") or "")[:120],
            "capability": cap,
            "params": _norm_params(n.get("params")),
        }
        cv = n.get("capability_version")
        if cv is not None:
            if not _is_int(cv) or cv < 1:
                raise CanvasError(f"节点 {nid} 的 capability_version 须为正整数")
            item["capability_version"] = cv
        if n.get("group"):
            gid = str(n["group"]).strip()
            if not _ID_RE.match(gid):
                raise CanvasError(f"节点 {nid} 引用的节点组 id 非法: {gid!r}")
            item["group"] = gid
        pos = _norm_pos(n.get("pos"))
        if pos is not None:
            item["pos"] = pos
        if n.get("note"):
            item["note"] = str(n["note"])[:500]
        nodes.append(item)

    groups: list[dict] = []
    seen_groups: set[str] = set()
    for gr in groups_raw:
        if not isinstance(gr, dict):
            raise CanvasError("节点组须为对象")
        gid = str(gr.get("id") or "").strip()
        if not _ID_RE.match(gid):
            raise CanvasError(f"节点组 id 非法: {gid!r}")
        if gid in seen_groups:
            raise CanvasError(f"节点组 id 重复: {gid}")
        seen_groups.add(gid)
        item = {
            "id": gid,
            "title": str(gr.get("title") or "")[:120],
            "params": _norm_params(gr.get("params")),
        }
        if gr.get("parent"):
            pid = str(gr["parent"]).strip()
            if not _ID_RE.match(pid):
                raise CanvasError(f"节点组 {gid} 的 parent 非法: {pid!r}")
            item["parent"] = pid
        if gr.get("collapsed"):
            item["collapsed"] = True
        pos = _norm_pos(gr.get("pos"))
        if pos is not None:
            item["pos"] = pos
        groups.append(item)

    edges: list[dict] = []
    seen_edges: set[str] = set()
    for i, e in enumerate(edges_raw):
        if not isinstance(e, dict):
            raise CanvasError("连线须为对象")
        ends = {}
        for key in ("from", "to"):
            v = e.get(key)
            if not isinstance(v, (list, tuple)) or len(v) != 2 or not all(isinstance(x, str) and x.strip() for x in v):
                raise CanvasError(f"连线 {key} 须为 [节点id, 端口名]")
            ends[key] = [v[0].strip(), v[1].strip()]
        eid = str(e.get("id") or "").strip()
        if not eid:
            eid = f"e{i + 1}"
            k = 2
            while eid in seen_edges:
                eid = f"e{i + 1}_{k}"
                k += 1
        if not _ID_RE.match(eid):
            raise CanvasError(f"连线 id 非法: {eid!r}")
        if eid in seen_edges:
            raise CanvasError(f"连线 id 重复: {eid}")
        seen_edges.add(eid)
        item = {"id": eid, "from": ends["from"], "to": ends["to"]}
        slot = e.get("slot")
        if slot is not None:
            if not _is_int(slot) or slot < 0:
                raise CanvasError(f"连线 {eid} 的 slot 须为非负整数")
            item["slot"] = slot
        edges.append(item)

    return {"schema": GRAPH_SCHEMA, "nodes": nodes, "edges": edges, "groups": groups}


# ---------------------------------------------------------------- 能力端口


def capability_ports(cap: dict) -> dict:
    """解析能力的端口表。

    能力规格声明了 ``ports`` 时以声明为准；否则推导：
    每个 ``inputs`` 键视为一个输入端口（类型 any），输出为单个端口 ``out``
    （prompt 组件为 text，其余按 response.media_type / output_media_type 推断）。
    """
    spec = cap.get("spec") or {}
    ctype = str(spec.get("type") or "").lower()
    inputs_spec = spec.get("inputs") or {}
    declared = spec.get("ports") if isinstance(spec.get("ports"), dict) else None
    if declared:
        ins: list[dict] = []
        for p in declared.get("inputs") or []:
            if not isinstance(p, dict):
                continue
            name = str(p.get("name") or "")
            bind = str(p.get("bind") or name)
            base = inputs_spec.get(bind.split(".", 1)[0]) or {}
            req = p.get("required") if "required" in p else bool(base.get("required"))
            ins.append(
                {
                    "name": name,
                    "type": str(p.get("type") or "any").lower(),
                    "required": bool(req),
                    "ordered": bool(p.get("ordered")),
                    "list": bool(p.get("list") or p.get("ordered")),
                    "bind": bind,
                }
            )
        outs = [
            {"name": str(p.get("name") or ""), "type": str(p.get("type") or "any").lower()}
            for p in declared.get("outputs") or []
            if isinstance(p, dict)
        ]
        return {"inputs": ins, "outputs": outs}

    ins = []
    for name, meta in inputs_spec.items():
        meta = meta if isinstance(meta, dict) else {}
        ins.append(
            {
                "name": name,
                "type": "any",
                "required": bool(meta.get("required")),
                "ordered": False,
                "list": False,
                "bind": name,
            }
        )
    out_type = "text" if ctype == "prompt" else ""
    resp = spec.get("response") or {}
    media = str(resp.get("media_type") or spec.get("output_media_type") or "").lower()
    if not out_type and media:
        out_type = media
    if not out_type:
        out_type = "any"
    return {"inputs": ins, "outputs": [{"name": "out", "type": out_type}]}


# ---------------------------------------------------------------- 规则检查


def _check_port_type(ctx: dict, params: dict) -> list[dict]:
    out: list[dict] = []
    ports = ctx["ports"]
    caps = ctx["caps"]
    for e in ctx["g"]["edges"]:
        s, sp = e["from"]
        d, dp = e["to"]
        ps, pd = ports.get(s), ports.get(d)
        if not ps or not pd or not caps.get(s) or not caps.get(d):
            continue
        sop = next((o for o in ps["outputs"] if o["name"] == sp), None)
        dip = next((i for i in pd["inputs"] if i["name"] == dp), None)
        if not sop or not dip:
            continue
        st, dt = sop["type"], dip["type"]
        if st in ("any", "asset") or dt in ("any", "asset") or st == dt:
            continue
        out.append(
            {
                "message": f"类型不匹配：{s}.{sp}（{st}）→ {d}.{dp}（{dt}）",
                "edge": e["id"],
            }
        )
    return out


def _check_unknown_param(ctx: dict, params: dict) -> list[dict]:
    from omni import invoke

    out: list[dict] = []
    for n in ctx["g"]["nodes"]:
        cap = ctx["caps"].get(n["id"])
        if not cap:
            continue
        known = {d["name"] for d in invoke.describe_inputs(cap)}
        for key in n["params"]:
            if key not in known:
                out.append(
                    {
                        "message": f"节点 {n['id']} 的参数 {key} 不在能力 {cap['name']} 的输入声明里",
                        "node": n["id"],
                    }
                )
    return out


def _check_version_drift(ctx: dict, params: dict) -> list[dict]:
    out: list[dict] = []
    for n in ctx["g"]["nodes"]:
        cap = ctx["caps"].get(n["id"])
        pinned = n.get("capability_version")
        if cap and pinned is not None and int(pinned) != int(cap.get("version") or 0):
            out.append(
                {
                    "message": f"节点 {n['id']} 绑定能力 {cap['name']} v{pinned}，当前已是 v{cap.get('version')}",
                    "node": n["id"],
                }
            )
    return out


def _check_capability_whitelist(ctx: dict, params: dict) -> list[dict]:
    allow = {str(x) for x in (params.get("allow") or [])}
    allow_types = {str(x).lower() for x in (params.get("allow_types") or [])}
    if not allow and not allow_types:
        return []
    out: list[dict] = []
    for n in ctx["g"]["nodes"]:
        cap = ctx["caps"].get(n["id"])
        if not cap:
            continue
        ctype = str((cap.get("spec") or {}).get("type") or "").lower()
        if cap["name"] in allow or ctype in allow_types:
            continue
        out.append(
            {
                "message": f"节点 {n['id']} 使用了契约白名单之外的能力: {cap['name']}（{ctype}）",
                "node": n["id"],
            }
        )
    return out


def _check_no_command(ctx: dict, params: dict) -> list[dict]:
    out: list[dict] = []
    for n in ctx["g"]["nodes"]:
        cap = ctx["caps"].get(n["id"])
        if cap and str((cap.get("spec") or {}).get("type") or "").lower() == "command":
            out.append({"message": f"节点 {n['id']} 使用了命令类能力 {cap['name']}", "node": n["id"]})
    return out


def _check_output_type_present(ctx: dict, params: dict) -> list[dict]:
    types = {str(t).lower() for t in (params.get("types") or [])}
    if not types:
        return []
    terminal = bool(params.get("terminal", True))
    used = {(e["from"][0], e["from"][1]) for e in ctx["g"]["edges"]}
    portmap = ctx["ports"]
    found = False
    for n in ctx["g"]["nodes"]:
        p = portmap.get(n["id"])
        if not p:
            continue
        for o in p["outputs"]:
            if o["type"] in types and (not terminal or (n["id"], o["name"]) not in used):
                found = True
    if found:
        return []
    suffix = "（且未被下游消费）" if terminal else ""
    return [{"message": f"图中缺少最终的 {'/'.join(sorted(types))} 类型输出{suffix}"}]


def _check_max_nodes(ctx: dict, params: dict) -> list[dict]:
    limit = params.get("max")
    if not _is_int(limit) or limit < 1:
        return []
    n = len(ctx["g"]["nodes"])
    if n > limit:
        return [{"message": f"节点数 {n} 超过契约上限 {limit}"}]
    return []


CHECKS = {
    "port_type": _check_port_type,
    "unknown_param": _check_unknown_param,
    "version_drift": _check_version_drift,
    "capability_whitelist": _check_capability_whitelist,
    "no_command": _check_no_command,
    "output_type_present": _check_output_type_present,
    "max_nodes": _check_max_nodes,
}

DEFAULT_RULES = {
    "port_type_mismatch": {"id": "port_type_mismatch", "check": "port_type", "level": "warn", "params": {}},
    "unknown_param": {"id": "unknown_param", "check": "unknown_param", "level": "warn", "params": {}},
    "capability_version_drift": {"id": "capability_version_drift", "check": "version_drift", "level": "warn", "params": {}},
}


# ---------------------------------------------------------------- 契约


def normalize_contract(raw: Any) -> dict:
    if not isinstance(raw, dict):
        raise CanvasError("契约须为对象")
    cid = str(raw.get("id") or "").strip()
    if not _ID_RE.match(cid):
        raise CanvasError(f"契约 id 非法: {cid!r}")
    ver = raw.get("version", 1)
    if not _is_int(ver) or ver < 1:
        raise CanvasError("契约 version 须为正整数")
    rules_raw = raw.get("rules") or []
    if not isinstance(rules_raw, list):
        raise CanvasError("契约 rules 须为列表")
    rules: list[dict] = []
    seen: set[str] = set()
    for r in rules_raw:
        if not isinstance(r, dict):
            raise CanvasError("契约规则须为对象")
        check = str(r.get("check") or "").strip()
        if check not in CHECKS:
            raise CanvasError(f"未知的规则检查: {check!r}")
        rid = str(r.get("id") or check).strip()
        if not _ID_RE.match(rid):
            raise CanvasError(f"规则 id 非法: {rid!r}")
        if rid in seen:
            raise CanvasError(f"规则 id 重复: {rid}")
        seen.add(rid)
        level = str(r.get("level") or "warn").strip().lower()
        if level not in LEVELS:
            raise CanvasError(f"规则 {rid} 的 level 须为 error / warn / off")
        params = r.get("params") or {}
        if not isinstance(params, dict):
            raise CanvasError(f"规则 {rid} 的 params 须为对象")
        rules.append({"id": rid, "check": check, "level": level, "params": params})
    return {
        "id": cid,
        "name": str(raw.get("name") or cid).strip()[:80],
        "description": str(raw.get("description") or "").strip()[:500],
        "version": ver,
        "rules": rules,
    }


def _official_contracts() -> list[dict]:
    d = cfg.CONFIG_DIR / "contracts"
    if not d.is_dir():
        return []
    out: list[dict] = []
    for p in sorted(d.glob("*.json")):
        try:
            c = normalize_contract(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError, CanvasError):
            continue
        out.append(c)
    return out


def list_contracts() -> list[dict]:
    """官方（config/contracts/*.json）与库内契约的最新版本清单。"""
    out = [
        {
            "id": c["id"],
            "name": c["name"],
            "version": c["version"],
            "description": c["description"],
            "rules": len(c["rules"]),
            "source": "official",
        }
        for c in _official_contracts()
    ]
    seen: set[str] = set()
    with store._db() as conn:
        rows = conn.execute("SELECT * FROM contracts ORDER BY id, version").fetchall()
    for r in rows:
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        latest = [x for x in rows if x["id"] == r["id"]][-1]
        try:
            payload = json.loads(latest["payload_json"] or "{}")
        except json.JSONDecodeError:
            payload = {}
        out.append(
            {
                "id": latest["id"],
                "name": latest["name"],
                "version": latest["version"],
                "description": str(payload.get("description") or ""),
                "rules": len(payload.get("rules") or []),
                "source": "db",
            }
        )
    return out


def load_contract(ref: Any, *, version: int | None = None) -> dict:
    """按 id 或名称加载契约：先查库表，再查官方 JSON；不存在抛 CanvasError。"""
    if isinstance(ref, dict):
        return normalize_contract(ref)
    ref = str(ref or "").strip()
    if not ref:
        raise CanvasError("契约 id 不能为空")
    with store._db() as conn:
        if version is not None:
            row = conn.execute(
                "SELECT * FROM contracts WHERE (id=? OR name=?) AND version=?", (ref, ref, int(version))
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM contracts WHERE id=? OR name=? ORDER BY version DESC LIMIT 1", (ref, ref)
            ).fetchone()
    if row:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except json.JSONDecodeError:
            raise CanvasError(f"契约 {ref} 数据损坏")
        payload["id"] = row["id"]
        payload["name"] = row["name"]
        payload["version"] = int(row["version"])
        return normalize_contract(payload)
    for c in _official_contracts():
        if c["id"] == ref or c["name"] == ref:
            return c
    raise CanvasError(f"契约不存在: {ref}")


def save_contract(payload: dict, *, scope: str = "team", created_by: int = 0) -> dict:
    """保存契约新版本；version 由库自增。"""
    c = normalize_contract(payload)
    with store._db() as conn:
        row = conn.execute("SELECT MAX(version) AS mv FROM contracts WHERE id=?", (c["id"],)).fetchone()
        c["version"] = int(row["mv"] or 0) + 1
        body = {k: v for k, v in c.items() if k != "version"}
        conn.execute(
            "INSERT INTO contracts(id,name,version,scope,payload_json,created_by,created_at) VALUES(?,?,?,?,?,?,?)",
            (c["id"], c["name"], c["version"], scope, json.dumps(body, ensure_ascii=False), int(created_by or 0), _now()),
        )
    return c


# ---------------------------------------------------------------- 校验


def _finding(level: str, code: str, message: str, *, rule: str = "structure", node: str | None = None,
             edge: str | None = None, group: str | None = None) -> dict:
    f: dict[str, Any] = {"level": level, "code": code, "rule": rule, "message": message}
    if node:
        f["node"] = node
    if edge:
        f["edge"] = edge
    if group:
        f["group"] = group
    return f


def _find_cycle(adj: dict[str, list[str]], alive: set[str]) -> list[str]:
    color = {n: 0 for n in alive}
    stack: list[str] = []

    def dfs(u: str) -> list[str]:
        color[u] = 1
        stack.append(u)
        for v in adj.get(u, []):
            if v not in alive:
                continue
            if color[v] == 1:
                return stack[stack.index(v):] + [v]
            if color[v] == 0:
                got = dfs(v)
                if got:
                    return got
        stack.pop()
        color[u] = 2
        return []

    for n in sorted(alive):
        if color[n] == 0:
            got = dfs(n)
            if got:
                return got
    return []


def validate_graph(
    graph: Any,
    *,
    owner_id: int | None = None,
    contract: Any = None,
    contract_version: int | None = None,
    template_params: set[str] | list[str] | None = None,
) -> dict:
    """校验图：内核结构检查 + 规则引擎。

    返回 ``{ok, findings, stats, rule_snapshot, contract}``；``ok`` 只取决于有无 error。
    ``template_params`` 非 None 表示按模板校验：未绑定的 ``$param.x`` 视为合法占位。
    """
    findings: list[dict] = []

    def add(level: str, code: str, message: str, **kw: Any) -> None:
        findings.append(_finding(level, code, message, **kw))

    try:
        g = _norm_graph(graph)
    except CanvasError as e:
        add("error", "structure.format", str(e))
        return {
            "ok": False,
            "findings": findings,
            "stats": {"nodes": 0, "edges": 0, "groups": 0, "errors": 1, "warnings": 0},
            "rule_snapshot": [],
            "contract": None,
        }

    contract_meta: dict | None = None
    rules: dict[str, dict] = {rid: dict(r) for rid, r in DEFAULT_RULES.items()}
    if contract:
        try:
            c = contract if isinstance(contract, dict) else load_contract(str(contract), version=contract_version)
            c = normalize_contract(c)
            contract_meta = {"id": c["id"], "name": c["name"], "version": c["version"]}
            for r in c["rules"]:
                rules[r["id"]] = dict(r)
        except CanvasError as e:
            add("error", "structure.contract_missing", f"契约无法加载: {e}")

    from omni import capabilities, invoke

    caps: dict[str, dict | None] = {}
    ports: dict[str, dict | None] = {}
    for n in g["nodes"]:
        cap = capabilities.get_capability("component", n["capability"])
        if cap and cap.get("status") != "active":
            add(
                "error",
                "structure.capability_inactive",
                f"节点 {n['id']} 引用的能力 {n['capability']} 已停用",
                node=n["id"],
            )
            cap = None
        if not cap:
            add(
                "error",
                "structure.unknown_capability",
                f"节点 {n['id']} 引用的能力不存在: {n['capability']}",
                node=n["id"],
            )
        caps[n["id"]] = cap
        ports[n["id"]] = capability_ports(cap) if cap else None

    groups = {gr["id"]: gr for gr in g["groups"]}
    node_ids = {n["id"] for n in g["nodes"]}
    declared = set(template_params) if template_params is not None else None

    for gr in g["groups"]:
        parent = gr.get("parent")
        if parent and parent not in groups:
            add("error", "structure.unknown_group", f"节点组 {gr['id']} 的上级组不存在: {parent}", group=gr["id"])
        seen_chain = {gr["id"]}
        cur = parent
        while cur and cur in groups:
            if cur in seen_chain:
                add("error", "structure.group_cycle", f"节点组存在循环嵌套: {gr['id']}", group=gr["id"])
                break
            seen_chain.add(cur)
            cur = groups[cur].get("parent")
        for s in _iter_strings([gr.get("title") or "", gr["params"]]):
            for name in _PLACEHOLDER_RE.findall(s):
                if declared is None:
                    add(
                        "error",
                        "structure.unresolved_param",
                        f"节点组 {gr['id']} 含未绑定的模板参数 $param.{name}",
                        group=gr["id"],
                    )
                elif name not in declared:
                    add(
                        "error",
                        "structure.undeclared_param",
                        f"节点组 {gr['id']} 使用了未声明的模板参数 $param.{name}",
                        group=gr["id"],
                    )

    for n in g["nodes"]:
        nid = n["id"]
        grp = groups.get(n.get("group") or "")
        if n.get("group") and not grp:
            add("error", "structure.unknown_group", f"节点 {nid} 使用了不存在的节点组: {n['group']}", node=nid)
        for s in _iter_strings([n.get("title") or "", n["params"]]):
            for name in _PLACEHOLDER_RE.findall(s):
                if declared is None:
                    add(
                        "error",
                        "structure.unresolved_param",
                        f"节点 {nid} 含未绑定的模板参数 $param.{name}",
                        node=nid,
                    )
                elif name not in declared:
                    add(
                        "error",
                        "structure.undeclared_param",
                        f"节点 {nid} 使用了未声明的模板参数 $param.{name}",
                        node=nid,
                    )
            if grp is not None:
                for name in _GROUP_REF_RE.findall(s):
                    if name not in grp["params"]:
                        add(
                            "error",
                            "structure.unresolved_group_ref",
                            f"节点 {nid} 引用了组 {grp['id']} 未定义的参数 $group.{name}",
                            node=nid,
                        )

    incoming: dict[tuple[str, str], list[dict]] = {}
    for e in g["edges"]:
        src, sp = e["from"]
        dst, dp = e["to"]
        ok = True
        if src not in node_ids:
            add("error", "structure.unknown_node", f"连线 {e['id']} 的起点节点不存在: {src}", edge=e["id"])
            ok = False
        if dst not in node_ids:
            add("error", "structure.unknown_node", f"连线 {e['id']} 的终点节点不存在: {dst}", edge=e["id"])
            ok = False
        if not ok:
            continue
        ps, pd = ports.get(src), ports.get(dst)
        if ps is not None and sp not in {o["name"] for o in ps["outputs"]}:
            add("error", "structure.unknown_port", f"连线 {e['id']} 引用了节点 {src} 不存在的输出端口: {sp}", edge=e["id"])
            ok = False
        if pd is not None and dp not in {i["name"] for i in pd["inputs"]}:
            add("error", "structure.unknown_port", f"连线 {e['id']} 引用了节点 {dst} 不存在的输入端口: {dp}", edge=e["id"])
            ok = False
        if ok:
            incoming.setdefault((dst, dp), []).append(e)

    for (dst, dp), es in incoming.items():
        p = ports.get(dst)
        d = next((i for i in p["inputs"] if i["name"] == dp), None) if p else None
        multi_ok = bool(d and (d.get("list") or d.get("ordered")))
        if len(es) > 1 and not multi_ok:
            add(
                "error",
                "structure.multiple_inputs",
                f"节点 {dst} 的输入端口 {dp} 只接受一条连线，实际 {len(es)} 条",
                edge=es[1]["id"],
            )
        if multi_ok:
            slots = [e["slot"] for e in es if e.get("slot") is not None]
            dups = {s for s in slots if slots.count(s) > 1}
            for s in sorted(dups):
                second = next(e for e in es if e.get("slot") == s and es.index(e) != slots.index(s))
                add(
                    "error",
                    "structure.duplicate_slot",
                    f"节点 {dst} 的有序输入端口 {dp} 上槽位 {s} 重复",
                    edge=second["id"],
                )

    # 环检测（Kahn）+ 环路径
    adj: dict[str, list[str]] = {n["id"]: [] for n in g["nodes"]}
    indeg = {n["id"]: 0 for n in g["nodes"]}
    for e in g["edges"]:
        s, t = e["from"][0], e["to"][0]
        if s in adj and t in adj:
            adj[s].append(t)
            indeg[t] += 1
    q = deque([n for n, d in indeg.items() if d == 0])
    visited = 0
    while q:
        x = q.popleft()
        visited += 1
        for y in adj[x]:
            indeg[y] -= 1
            if indeg[y] == 0:
                q.append(y)
    if visited < len(adj):
        alive = {n for n, d in indeg.items() if d > 0}
        cycle = _find_cycle(adj, alive)
        add(
            "error",
            "structure.cycle",
            "图中存在环: " + " → ".join(cycle) if cycle else "图中存在环",
            node=cycle[0] if cycle else None,
        )

    # 必填参数与资产归属
    for n in g["nodes"]:
        nid = n["id"]
        cap = caps.get(nid)
        if not cap:
            continue
        grp = groups.get(n.get("group") or "")
        p_in = ports[nid]["inputs"]
        wired = {p["bind"].split(".", 1)[0] for p in p_in if incoming.get((nid, p["name"]))}
        try:
            desc = invoke.describe_inputs(cap)
        except Exception:
            desc = []
        for d in desc:
            name = d["name"]
            if not d.get("required") or "default" in d:
                continue
            val = n["params"].get(name)
            satisfied = False
            if name in wired:
                satisfied = True
            elif val is not None and (not isinstance(val, str) or val.strip() != ""):
                if isinstance(val, str):
                    refs = _GROUP_REF_RE.findall(val)
                    bad = bool(refs) and (grp is None or any(r not in grp["params"] for r in refs))
                    satisfied = not bad
                else:
                    satisfied = True
            if not satisfied:
                add("error", "structure.missing_param", f"节点 {nid} 缺少必填参数: {name}", node=nid)

        for name, meta in ((cap.get("spec") or {}).get("inputs") or {}).items():
            if not isinstance(meta, dict) or meta.get("type") != "asset":
                continue
            val = n["params"].get(name)
            if isinstance(val, str):
                m = _GROUP_REF_RE.fullmatch(val.strip())
                if m and grp is not None and m.group(1) in grp["params"]:
                    val = grp["params"][m.group(1)]
            if not isinstance(val, str) or not val.strip():
                continue
            if _PLACEHOLDER_RE.search(val):
                continue
            asset = store.get_asset(val)
            if not asset:
                add(
                    "error",
                    "structure.asset_missing",
                    f"节点 {nid} 的参数 {name} 引用了不存在的素材: {val}",
                    node=nid,
                )
            elif owner_id is not None and int(asset.get("user_id") or 0) != int(owner_id):
                add(
                    "error",
                    "structure.asset_forbidden",
                    f"节点 {nid} 的参数 {name} 引用了无权访问的素材: {val}",
                    node=nid,
                )

    # 约定规则（数据驱动）
    ctx = {
        "g": g,
        "caps": caps,
        "ports": ports,
        "incoming": incoming,
        "owner_id": owner_id,
        "nodes": {n["id"]: n for n in g["nodes"]},
        "groups": groups,
    }
    rule_snapshot: list[dict] = []
    for rid, rule in rules.items():
        level = str(rule.get("level") or "warn").lower()
        if level == "off":
            continue
        check = str(rule.get("check") or "")
        fn = CHECKS.get(check)
        if fn is None:
            add("warn", "rule.unknown_check", f"规则 {rid} 使用了未知检查: {check}", rule=rid)
            continue
        rule_snapshot.append({"id": rid, "check": check, "level": level, "params": rule.get("params") or {}})
        for item in fn(ctx, rule.get("params") or {}):
            add(
                level,
                f"rule.{check}",
                item["message"],
                rule=rid,
                node=item.get("node"),
                edge=item.get("edge"),
                group=item.get("group"),
            )

    errors = sum(1 for f in findings if f["level"] == "error")
    warnings = sum(1 for f in findings if f["level"] == "warn")
    return {
        "ok": errors == 0,
        "findings": findings,
        "stats": {
            "nodes": len(g["nodes"]),
            "edges": len(g["edges"]),
            "groups": len(g["groups"]),
            "errors": errors,
            "warnings": warnings,
        },
        "rule_snapshot": rule_snapshot,
        "contract": contract_meta,
    }


# ---------------------------------------------------------------- 模板


def _norm_params_schema(raw: Any) -> list[dict]:
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise CanvasError("params_schema 须为列表")
    out: list[dict] = []
    seen: set[str] = set()
    for p in raw:
        if not isinstance(p, dict):
            raise CanvasError("params_schema 项须为对象")
        name = str(p.get("name") or "").strip()
        if not _PARAM_NAME_RE.match(name):
            raise CanvasError(f"模板参数名非法: {name!r}")
        if name in seen:
            raise CanvasError(f"模板参数重名: {name}")
        seen.add(name)
        typ = str(p.get("type") or "text").strip().lower()
        if not _TYPE_RE.match(typ):
            raise CanvasError(f"模板参数 {name} 的 type 非法: {typ!r}")
        d: dict[str, Any] = {"name": name, "type": typ, "required": bool(p.get("required"))}
        if "default" in p and p["default"] is not None:
            try:
                json.dumps(p["default"], ensure_ascii=False)
            except (TypeError, ValueError):
                raise CanvasError(f"模板参数 {name} 的 default 须可序列化为 JSON")
            d["default"] = p["default"]
        if p.get("description"):
            d["description"] = str(p["description"])[:200]
        out.append(d)
    return out


def _norm_template_ports(raw: Any) -> dict:
    if raw in (None, "", {}):
        return {"inputs": [], "outputs": []}
    if not isinstance(raw, dict):
        raise CanvasError("模板 ports 须为对象")
    out: dict[str, list] = {}
    for side in ("inputs", "outputs"):
        items = raw.get(side) or []
        if not isinstance(items, list):
            raise CanvasError(f"模板 ports.{side} 须为列表")
        norm: list[dict] = []
        seen: set[str] = set()
        for it in items:
            if not isinstance(it, dict):
                raise CanvasError("模板端口须为对象")
            name = str(it.get("name") or "").strip()
            if not _PARAM_NAME_RE.match(name):
                raise CanvasError(f"模板端口名非法: {name!r}")
            if name in seen:
                raise CanvasError(f"模板端口重名: {name}")
            seen.add(name)
            typ = str(it.get("type") or "any").strip().lower()
            if not _TYPE_RE.match(typ):
                raise CanvasError(f"模板端口 {name} 的 type 非法: {typ!r}")
            d: dict[str, Any] = {"name": name, "type": typ}
            if it.get("description"):
                d["description"] = str(it["description"])[:200]
            if side == "inputs":
                if it.get("required"):
                    d["required"] = True
                if it.get("ordered"):
                    d["ordered"] = True
                if it.get("bind"):
                    bind = str(it["bind"]).strip()
                    if not _PORT_BIND_RE.match(bind):
                        raise CanvasError(f"模板端口 {name} 的 bind 非法: {bind!r}")
                    d["bind"] = bind
            norm.append(d)
        out[side] = norm
    return {"inputs": out["inputs"], "outputs": out["outputs"]}


def normalize_template_payload(raw: Any) -> dict:
    if not isinstance(raw, dict):
        raise CanvasError("模板须为对象")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise CanvasError("模板缺少 name")
    if len(name) > 80:
        raise CanvasError("模板 name 过长")
    kind = str(raw.get("kind") or "full").strip().lower()
    if kind not in TEMPLATE_KINDS:
        raise CanvasError("模板 kind 须为 full 或 fragment")
    return {
        "kind": kind,
        "name": name,
        "description": str(raw.get("description") or "").strip()[:500],
        "params_schema": _norm_params_schema(raw.get("params_schema")),
        "ports": _norm_template_ports(raw.get("ports")),
        "graph": _norm_graph(raw.get("graph")),
    }


def validate_template(raw: Any, *, owner_id: int | None = None) -> dict:
    """校验模板：占位符声明、按模板模式校验图结构（未绑定 $param 不算缺参）。"""
    try:
        t = normalize_template_payload(raw)
    except CanvasError as e:
        f = _finding("error", "template.format", str(e), rule="template")
        return {"ok": False, "findings": [f], "stats": {}, "capabilities": [], "template": None}
    declared = {p["name"] for p in t["params_schema"]}
    val = validate_graph(t["graph"], owner_id=owner_id, template_params=declared)
    findings = list(val["findings"])
    used: set[str] = set()
    for s in _iter_strings(t["graph"]):
        used.update(_PLACEHOLDER_RE.findall(s))
    for p in t["params_schema"]:
        if p["name"] not in used:
            findings.append(
                _finding("warn", "template.unused_param", f"模板参数 {p['name']} 没有被使用", rule="template")
            )
    errors = sum(1 for f in findings if f["level"] == "error")
    warnings = sum(1 for f in findings if f["level"] == "warn")
    caps = sorted({n["capability"] for n in t["graph"]["nodes"]})
    stats = dict(val["stats"])
    stats["errors"] = errors
    stats["warnings"] = warnings
    return {"ok": errors == 0, "findings": findings, "stats": stats, "capabilities": caps, "template": t}


def _template_row(row: Any, ver: Any, *, source: str = "db") -> dict:
    try:
        graph = json.loads(ver["graph_json"])
    except json.JSONDecodeError:
        graph = copy.deepcopy(_EMPTY_GRAPH)
    try:
        schema = json.loads(ver["params_schema"] or "[]")
    except json.JSONDecodeError:
        schema = []
    try:
        ports = json.loads(ver["ports_json"] or "{}")
    except json.JSONDecodeError:
        ports = {"inputs": [], "outputs": []}
    try:
        caps = json.loads(ver["capabilities_json"] or "[]")
    except json.JSONDecodeError:
        caps = []
    return {
        "id": row["id"],
        "kind": row["kind"],
        "scope": row["scope"],
        "owner_id": int(row["owner_id"] or 0),
        "name": row["name"],
        "description": row["description"],
        "version": int(ver["version"]),
        "graph": graph,
        "params_schema": schema,
        "ports": ports,
        "capabilities": caps,
        "note": ver["note"],
        "created_by": int(ver["created_by"] or 0),
        "created_at": ver["created_at"],
        "source": source,
    }


def save_template(
    name: str,
    kind: str = "full",
    *,
    scope: str = "personal",
    owner_id: int = 0,
    description: str = "",
    graph: Any = None,
    params_schema: Any = None,
    ports: Any = None,
    note: str = "",
    created_by: int = 0,
    allow_command: bool = False,
) -> dict:
    """保存模板；同 kind/scope/owner/name 再存版本 +1。校验不过或团队模板含命令能力时拒绝。"""
    if scope not in ("personal", "team"):
        raise CanvasError("模板 scope 须为 personal 或 team")
    payload = {
        "kind": kind,
        "name": name,
        "description": description,
        "params_schema": params_schema or [],
        "ports": ports or {},
        "graph": graph or {},
    }
    res = validate_template(payload, owner_id=owner_id or None)
    if not res["ok"]:
        msgs = "；".join(f["message"] for f in res["findings"] if f["level"] == "error")
        raise CanvasError("模板校验失败: " + msgs[:500])
    t = res["template"]
    if scope == "team" and not allow_command:
        from omni import capabilities

        bad = []
        for n in t["graph"]["nodes"]:
            cap = capabilities.get_capability("component", n["capability"])
            if cap and str((cap.get("spec") or {}).get("type") or "").lower() == "command":
                bad.append(f"{n['id']}:{n['capability']}")
        if bad:
            raise CanvasError("团队模板不能包含命令类能力（需管理员确认）: " + ", ".join(bad))
    now = _now()
    with store._db() as conn:
        row = conn.execute(
            "SELECT * FROM templates WHERE kind=? AND scope=? AND owner_id=? AND name=?",
            (t["kind"], scope, int(owner_id or 0), t["name"]),
        ).fetchone()
        if row:
            tid = row["id"]
            version = int(row["latest_version"]) + 1
            conn.execute(
                "UPDATE templates SET description=?, latest_version=?, updated_at=? WHERE id=?",
                (t["description"], version, now, tid),
            )
        else:
            tid = _new_id("tpl")
            version = 1
            conn.execute(
                "INSERT INTO templates(id,kind,scope,owner_id,name,description,latest_version,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (tid, t["kind"], scope, int(owner_id or 0), t["name"], t["description"], 1, now, now),
            )
        conn.execute(
            "INSERT INTO template_versions(template_id,version,graph_json,params_schema,ports_json,"
            "capabilities_json,note,created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                tid,
                version,
                json.dumps(t["graph"], ensure_ascii=False),
                json.dumps(t["params_schema"], ensure_ascii=False),
                json.dumps(t["ports"], ensure_ascii=False),
                json.dumps(res["capabilities"], ensure_ascii=False),
                (note or "")[:200],
                int(created_by or owner_id or 0),
                now,
            ),
        )
    out = get_template(tid, owner_id=owner_id or None, version=version)
    assert out is not None
    out["validation"] = res
    return out


def _official_template_entries() -> list[tuple[str, dict]]:
    d = cfg.CONFIG_DIR / "templates"
    if not d.is_dir():
        return []
    out: list[tuple[str, dict]] = []
    for p in sorted(d.glob("*.json")):
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(raw, dict):
            continue
        raw = dict(raw)
        raw.setdefault("id", p.stem)
        out.append((p.stem, raw))
    return out


def get_template(ref: str, *, owner_id: int | None = None, version: int | None = None) -> dict | None:
    """按 id 或名称取模板：个人（本人）> 团队 > 官方文件。"""
    ref = str(ref or "").strip()
    if not ref:
        return None
    with store._db() as conn:
        rows = conn.execute(
            "SELECT t.id, t.kind, t.scope, t.owner_id, t.name, t.description, v.version, v.graph_json,"
            " v.params_schema, v.ports_json, v.capabilities_json, v.note, v.created_by, v.created_at"
            " FROM templates t JOIN template_versions v ON v.template_id=t.id"
            " WHERE (t.id=? OR t.name=?) AND v.version = COALESCE(?, t.latest_version)",
            (ref, ref, int(version) if version is not None else None),
        ).fetchall()
    uid = int(owner_id) if owner_id is not None else -1

    def rank(r: Any) -> int:
        if r["scope"] == "personal":
            return 0 if int(r["owner_id"] or 0) == uid else 2
        return 1

    rows = sorted(rows, key=rank)
    for r in rows:
        if r["scope"] == "personal" and owner_id is not None and int(r["owner_id"] or 0) != uid:
            continue
        return _template_row(r, r)
    for stem, raw in _official_template_entries():
        tid = str(raw.get("id") or stem)
        name = str(raw.get("name") or "")
        if ref not in (tid, name):
            continue
        fver = raw.get("version", 1)
        if not _is_int(fver) or fver < 1:
            fver = 1
        if version is not None and int(version) != int(fver):
            continue
        try:
            t = normalize_template_payload(raw)
        except CanvasError:
            continue
        return {
            "id": tid,
            "kind": t["kind"],
            "scope": "official",
            "owner_id": 0,
            "name": t["name"],
            "description": t["description"],
            "version": int(fver),
            "graph": t["graph"],
            "params_schema": t["params_schema"],
            "ports": t["ports"],
            "capabilities": sorted({n["capability"] for n in t["graph"]["nodes"]}),
            "note": "",
            "created_by": 0,
            "created_at": "",
            "source": "official",
        }
    return None


def list_templates(*, owner_id: int | None = None, kind: str | None = None, scope: str | None = None) -> list[dict]:
    """列出模板元信息（不含图）：个人、团队、官方。"""
    out: list[dict] = []
    uid = None if owner_id is None else int(owner_id)
    with store._db() as conn:
        rows = conn.execute(
            "SELECT t.id, t.kind, t.scope, t.owner_id, t.name, t.description, t.latest_version,"
            " t.created_at, t.updated_at, v.capabilities_json"
            " FROM templates t JOIN template_versions v ON v.template_id=t.id AND v.version=t.latest_version"
            " ORDER BY t.updated_at DESC, t.id"
        ).fetchall()
    for r in rows:
        if r["scope"] == "personal" and uid is not None and int(r["owner_id"] or 0) != uid:
            continue
        if scope and r["scope"] != scope:
            continue
        if kind and r["kind"] != kind:
            continue
        try:
            caps = json.loads(r["capabilities_json"] or "[]")
        except json.JSONDecodeError:
            caps = []
        out.append(
            {
                "id": r["id"],
                "kind": r["kind"],
                "scope": r["scope"],
                "owner_id": int(r["owner_id"] or 0),
                "name": r["name"],
                "description": r["description"],
                "version": int(r["latest_version"]),
                "capabilities": caps,
                "updated_at": r["updated_at"],
                "source": "db",
            }
        )
    if scope in (None, "", "official"):
        for stem, raw in _official_template_entries():
            try:
                t = normalize_template_payload(raw)
            except CanvasError:
                continue
            if kind and t["kind"] != kind:
                continue
            out.append(
                {
                    "id": str(raw.get("id") or stem),
                    "kind": t["kind"],
                    "scope": "official",
                    "owner_id": 0,
                    "name": t["name"],
                    "description": t["description"],
                    "version": int(raw.get("version", 1) or 1),
                    "capabilities": sorted({n["capability"] for n in t["graph"]["nodes"]}),
                    "updated_at": "",
                    "source": "official",
                }
            )
    return out


def _bind_params(obj: Any, values: dict) -> Any:
    """把 $param.<name> 替换为绑定值；整串只有一个占位符时保留原类型。"""
    if isinstance(obj, str):
        m = re.fullmatch(r"\$param\.([A-Za-z_][A-Za-z0-9_]*)", obj)
        if m and m.group(1) in values:
            return copy.deepcopy(values[m.group(1)])

        def sub(mt: re.Match) -> str:
            v = values.get(mt.group(1), "")
            if isinstance(v, (dict, list)):
                return json.dumps(v, ensure_ascii=False)
            if v is None:
                return ""
            return str(v)

        return _PLACEHOLDER_RE.sub(sub, obj)
    if isinstance(obj, list):
        return [_bind_params(v, values) for v in obj]
    if isinstance(obj, dict):
        return {str(k): _bind_params(v, values) for k, v in obj.items()}
    return copy.deepcopy(obj)


def instantiate_template(
    ref: str,
    values: dict | None = None,
    *,
    owner_id: int | None = None,
    version: int | None = None,
) -> dict:
    """绑定模板参数并校验，返回 ``{graph, template, validation}``；缺必填参数抛 CanvasError。"""
    if isinstance(ref, dict):
        t = normalize_template_payload(ref)
        tpl = {
            "id": "",
            "kind": t["kind"],
            "name": t["name"],
            "version": int(ref.get("version") or 1),
            "graph": t["graph"],
            "params_schema": t["params_schema"],
            "ports": t["ports"],
            "capabilities": sorted({n["capability"] for n in t["graph"]["nodes"]}),
        }
    else:
        tpl = get_template(ref, owner_id=owner_id, version=version)
        if not tpl:
            raise CanvasError(f"模板不存在: {ref}")
    values = dict(values or {})
    declared = {p["name"]: p for p in tpl["params_schema"]}
    unknown = sorted(k for k in values if k not in declared)
    if unknown:
        raise CanvasError("未知模板参数: " + ", ".join(unknown))
    bound: dict[str, Any] = {}
    for name, p in declared.items():
        v = values.get(name)
        if v is None or (isinstance(v, str) and v.strip() == ""):
            if "default" in p:
                v = p["default"]
            elif p.get("required"):
                raise CanvasError(f"缺少模板参数: {name}")
            else:
                v = ""
        bound[name] = v
    graph = _norm_graph(_bind_params(tpl["graph"], bound))
    val = validate_graph(graph, owner_id=owner_id)
    return {
        "graph": graph,
        "template": {"id": tpl["id"], "version": tpl["version"], "kind": tpl["kind"], "name": tpl["name"]},
        "validation": val,
    }


# ---------------------------------------------------------------- 画布存储


def _first_error_text(val: dict) -> str:
    return "；".join(f["message"] for f in val.get("findings", []) if f["level"] == "error")[:500]


def _canvas_row_or_raise(canvas_id: str, owner_id: int | None = None) -> dict:
    with store._db() as conn:
        row = conn.execute("SELECT * FROM canvases WHERE id=?", (canvas_id,)).fetchone()
    if not row:
        raise CanvasNotFound(f"画布不存在: {canvas_id}")
    if owner_id is not None and int(row["owner_id"] or 0) != int(owner_id):
        raise CanvasNotFound(f"画布不存在: {canvas_id}")
    return dict(row)


def new_canvas(
    owner_id: int,
    title: str,
    graph: Any = None,
    *,
    contract_id: str = "",
    template: dict | None = None,
    note: str = "",
    source: str = "human",
    created_by: int | None = None,
    require_valid: bool = False,
) -> dict:
    """创建画布与 v1 快照。默认允许保存草稿（不合规只体现在校验结果里），require_valid 时阻断。"""
    store.init_db()
    g = _norm_graph(graph)
    title = (title or "").strip()[:120] or "未命名画布"
    contract_version: int | None = None
    if contract_id:
        c = load_contract(contract_id)
        contract_id = c["id"]
        contract_version = int(c["version"])
    owner = int(owner_id or 0)
    val = validate_graph(
        g,
        owner_id=owner if owner else None,
        contract=contract_id or None,
        contract_version=contract_version,
    )
    if require_valid and not val["ok"]:
        raise CanvasError("校验未通过: " + _first_error_text(val))
    cid = _new_id("cv")
    now = _now()
    gj = json.dumps(g, ensure_ascii=False)
    snap = json.dumps(val["rule_snapshot"], ensure_ascii=False)
    tpl = template or {}
    with store._db() as conn:
        conn.execute(
            "INSERT INTO canvases(id,owner_id,title,contract_id,contract_version,template_id,template_version,"
            "graph_json,version,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                cid,
                owner,
                title,
                contract_id or "",
                contract_version,
                str(tpl.get("id") or ""),
                int(tpl["version"]) if tpl.get("version") is not None else None,
                gj,
                1,
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO canvas_versions(canvas_id,version,graph_json,note,source,rule_snapshot,label,"
            "created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (cid, 1, gj, (note or "")[:300], source, snap, "", int(created_by if created_by is not None else owner), now),
        )
        conn.execute(
            "INSERT INTO canvas_events(canvas_id,version,kind,payload_json,created_at) VALUES(?,?,?,?,?)",
            (cid, 1, "create", json.dumps({"source": source, "note": note or ""}, ensure_ascii=False), now),
        )
    out = get_canvas(cid)
    out["validation"] = val
    return out


def get_canvas(canvas_id: str, owner_id: int | None = None, *, version: int | None = None) -> dict:
    row = _canvas_row_or_raise(canvas_id, owner_id)
    if version is not None and int(version) != int(row["version"]):
        with store._db() as conn:
            vr = conn.execute(
                "SELECT * FROM canvas_versions WHERE canvas_id=? AND version=?", (canvas_id, int(version))
            ).fetchone()
        if not vr:
            raise CanvasError(f"版本不存在: v{version}")
        graph = json.loads(vr["graph_json"])
        wanted = int(version)
    else:
        graph = json.loads(row["graph_json"])
        wanted = int(row["version"])
    return {
        "id": row["id"],
        "owner_id": int(row["owner_id"] or 0),
        "title": row["title"],
        "contract_id": row["contract_id"] or "",
        "contract_version": row["contract_version"],
        "template_id": row["template_id"] or "",
        "template_version": row["template_version"],
        "graph": graph,
        "version": wanted,
        "current_version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def list_canvases(owner_id: int | None = None, limit: int = 100) -> list[dict]:
    with store._db() as conn:
        if owner_id is None:
            rows = conn.execute(
                "SELECT id,owner_id,title,contract_id,contract_version,template_id,template_version,version,"
                "created_at,updated_at FROM canvases ORDER BY updated_at DESC, id LIMIT ?",
                (int(limit),),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id,owner_id,title,contract_id,contract_version,template_id,template_version,version,"
                "created_at,updated_at FROM canvases WHERE owner_id=? ORDER BY updated_at DESC, id LIMIT ?",
                (int(owner_id), int(limit)),
            ).fetchall()
    return [dict(r) for r in rows]


def update_graph(
    canvas_id: str,
    owner_id: int | None,
    graph: Any,
    *,
    expected_version: int | None = None,
    note: str = "",
    source: str = "human",
    created_by: int | None = None,
    force_version: bool = False,
) -> dict:
    """保存新版本（图规范不变且 force_version=False 时不产生新版本）。"""
    store.init_db()
    row = _canvas_row_or_raise(canvas_id, owner_id)
    cur = int(row["version"])
    if expected_version is not None and int(expected_version) != cur:
        raise VersionConflict(f"版本冲突：当前 v{cur}，提交基于 v{expected_version}")
    g = _norm_graph(graph)
    old = json.loads(row["graph_json"])
    unchanged = json.dumps(old, sort_keys=True, ensure_ascii=False) == json.dumps(g, sort_keys=True, ensure_ascii=False)
    val = validate_graph(
        g,
        owner_id=int(row["owner_id"] or 0) if int(row["owner_id"] or 0) else None,
        contract=row["contract_id"] or None,
        contract_version=row["contract_version"],
    )
    if unchanged and not force_version:
        out = get_canvas(canvas_id)
        out["validation"] = val
        return out
    new_version = cur + 1
    now = _now()
    gj = json.dumps(g, ensure_ascii=False)
    snap = json.dumps(val["rule_snapshot"], ensure_ascii=False)
    with store._db() as conn:
        conn.execute(
            "INSERT INTO canvas_versions(canvas_id,version,graph_json,note,source,rule_snapshot,label,"
            "created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                canvas_id,
                new_version,
                gj,
                (note or "")[:300],
                source,
                snap,
                "",
                int(created_by if created_by is not None else (row["owner_id"] or 0)),
                now,
            ),
        )
        conn.execute(
            "UPDATE canvases SET graph_json=?, version=?, updated_at=? WHERE id=?", (gj, new_version, now, canvas_id)
        )
        conn.execute(
            "INSERT INTO canvas_events(canvas_id,version,kind,payload_json,created_at) VALUES(?,?,?,?,?)",
            (canvas_id, new_version, "save", json.dumps({"source": source, "note": note or ""}, ensure_ascii=False), now),
        )
    out = get_canvas(canvas_id)
    out["validation"] = val
    return out


def canvas_validation(
    canvas_id: str,
    *,
    owner_id: int | None = None,
    version: int | None = None,
    contract: Any = None,
) -> dict:
    """校验画布当前（或指定）版本；不传 contract 时用画布绑定的契约。"""
    cv = get_canvas(canvas_id, owner_id, version=version)
    use_contract = contract if contract else (cv["contract_id"] or None)
    use_ver = cv["contract_version"] if (contract is None or contract == cv["contract_id"]) else None
    return validate_graph(
        cv["graph"],
        owner_id=int(cv["owner_id"]) if int(cv["owner_id"]) else None,
        contract=use_contract,
        contract_version=use_ver,
    )


def versions(canvas_id: str, owner_id: int | None = None) -> list[dict]:
    _canvas_row_or_raise(canvas_id, owner_id)
    with store._db() as conn:
        rows = conn.execute(
            "SELECT version,note,source,rule_snapshot,label,created_by,created_at"
            " FROM canvas_versions WHERE canvas_id=? ORDER BY version DESC",
            (canvas_id,),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["rule_snapshot"] = json.loads(d.get("rule_snapshot") or "[]")
        except json.JSONDecodeError:
            d["rule_snapshot"] = []
        out.append(d)
    return out


def rollback(canvas_id: str, owner_id: int | None, target_version: int, *, note: str = "") -> dict:
    """回滚：用旧快照生成一个新版本，历史不删除。"""
    row = _canvas_row_or_raise(canvas_id, owner_id)
    with store._db() as conn:
        vr = conn.execute(
            "SELECT graph_json FROM canvas_versions WHERE canvas_id=? AND version=?", (canvas_id, int(target_version))
        ).fetchone()
    if not vr:
        raise CanvasError(f"版本不存在: v{target_version}")
    graph = json.loads(vr["graph_json"])
    return update_graph(
        canvas_id,
        owner_id,
        graph,
        expected_version=int(row["version"]),
        note=note or f"回滚到 v{target_version}",
        source="rollback",
        force_version=True,
    )


def label_version(canvas_id: str, owner_id: int | None, version: int, label: str) -> bool:
    _canvas_row_or_raise(canvas_id, owner_id)
    with store._db() as conn:
        cur = conn.execute(
            "UPDATE canvas_versions SET label=? WHERE canvas_id=? AND version=?",
            ((label or "").strip()[:60], canvas_id, int(version)),
        )
        if cur.rowcount == 0:
            raise CanvasError(f"版本不存在: v{version}")
    return True


def delete_canvas(canvas_id: str, owner_id: int | None = None) -> bool:
    _canvas_row_or_raise(canvas_id, owner_id)
    with store._db() as conn:
        conn.execute("DELETE FROM canvas_versions WHERE canvas_id=?", (canvas_id,))
        conn.execute("DELETE FROM canvas_events WHERE canvas_id=?", (canvas_id,))
        conn.execute("DELETE FROM node_runs WHERE canvas_id=?", (canvas_id,))
        conn.execute("DELETE FROM canvases WHERE id=?", (canvas_id,))
    return True


def list_events(canvas_id: str, owner_id: int | None = None, limit: int = 200) -> list[dict]:
    _canvas_row_or_raise(canvas_id, owner_id)
    with store._db() as conn:
        rows = conn.execute(
            "SELECT * FROM canvas_events WHERE canvas_id=? ORDER BY seq DESC LIMIT ?", (canvas_id, int(limit))
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["payload"] = json.loads(d.get("payload_json") or "{}")
        except json.JSONDecodeError:
            d["payload"] = {}
        d.pop("payload_json", None)
        out.append(d)
    return out


def create_from_template(
    ref: str,
    values: dict | None = None,
    *,
    owner_id: int = 0,
    title: str | None = None,
    version: int | None = None,
    contract_id: str = "",
    note: str = "",
    require_valid: bool = True,
) -> dict:
    """从模板实例化并创建画布。"""
    res = instantiate_template(ref, values, owner_id=owner_id or None, version=version)
    if require_valid and not res["validation"]["ok"]:
        raise CanvasError("模板实例化校验未通过: " + _first_error_text(res["validation"]))
    tpl = res["template"]
    return new_canvas(
        owner_id,
        title or tpl["name"],
        res["graph"],
        contract_id=contract_id,
        template={"id": tpl["id"], "version": tpl["version"]},
        note=note,
        source="template",
    )


# ---------------------------------------------------------------- 变更操作（apply）


def _next_edge_id(graph: dict) -> str:
    used = {e["id"] for e in graph.get("edges", [])}
    n = 1
    while f"e{n}" in used:
        n += 1
    return f"e{n}"


def _find_node(graph: dict, nid: str) -> dict:
    for n in graph.get("nodes", []):
        if n["id"] == nid:
            return n
    raise CanvasError(f"节点不存在: {nid}")


def _find_edge(graph: dict, eid: str) -> dict:
    for e in graph.get("edges", []):
        if e["id"] == eid:
            return e
    raise CanvasError(f"连线不存在: {eid}")


def _merge_entity_fields(target: dict, raw: dict, *, skip: tuple[str, ...], removable: tuple[str, ...]) -> None:
    """把 raw 的字段合并进节点 / 组；removable 中的字段为 None 或空串时移除。"""
    for k, v in raw.items():
        if k in skip:
            continue
        if k in removable and (v is None or v == ""):
            target.pop(k, None)
        elif k == "collapsed" and v is False:
            target.pop(k, None)
        elif v is None and k in removable:
            target.pop(k, None)
        else:
            target[k] = v


def _apply_one(graph: dict, raw: dict) -> None:
    op = str(raw.get("op") or "").strip()
    if op == "add_node":
        nid = str(raw.get("id") or "").strip()
        if not nid:
            raise CanvasError("缺少节点 id")
        if any(n["id"] == nid for n in graph["nodes"]):
            raise CanvasError(f"节点已存在: {nid}")
        node: dict[str, Any] = {}
        if isinstance(raw.get("node"), dict):
            node.update(copy.deepcopy(raw["node"]))
        node.update({k: v for k, v in raw.items() if k not in ("op", "node")})
        node["id"] = nid
        graph["nodes"].append(node)
        return

    if op == "update_node":
        node = _find_node(graph, str(raw.get("id") or ""))
        fields: dict[str, Any] = {}
        if isinstance(raw.get("node"), dict):
            fields.update(raw["node"])
        fields.update({k: v for k, v in raw.items() if k not in ("op", "node")})
        params = copy.deepcopy(node.get("params") or {})
        if "params" in fields:
            if fields["params"] is None:
                params = {}
            elif not isinstance(fields["params"], dict):
                raise CanvasError("params 须为对象")
            else:
                params = copy.deepcopy(fields["params"])
        if isinstance(fields.get("set_params"), dict):
            params.update(copy.deepcopy(fields["set_params"]))
        if isinstance(fields.get("unset_params"), list):
            for k in fields["unset_params"]:
                params.pop(str(k), None)
        old_cap = node.get("capability")
        for k, v in fields.items():
            if k in ("id", "set_params", "unset_params", "params"):
                continue
            if k in ("group", "pos", "note", "capability_version") and (v is None or v == ""):
                node.pop(k, None)
            elif k == "collapsed" and v is False:
                node.pop(k, None)
            else:
                node[k] = v
        node["params"] = params
        if "capability" in fields and fields["capability"] != old_cap and "capability_version" not in fields:
            node.pop("capability_version", None)
        return

    if op == "remove_node":
        nid = str(raw.get("id") or "")
        _find_node(graph, nid)
        graph["nodes"] = [n for n in graph["nodes"] if n["id"] != nid]
        graph["edges"] = [e for e in graph["edges"] if e["from"][0] != nid and e["to"][0] != nid]
        return

    if op == "set_node_group":
        node = _find_node(graph, str(raw.get("id") or ""))
        gid = raw.get("group")
        if gid in (None, ""):
            node.pop("group", None)
        else:
            node["group"] = str(gid).strip()
        return

    if op == "add_edge":
        eid = str(raw.get("id") or "").strip() or _next_edge_id(graph)
        if any(e["id"] == eid for e in graph["edges"]):
            raise CanvasError(f"连线已存在: {eid}")
        src, dst = raw.get("from"), raw.get("to")
        if not isinstance(src, (list, tuple)) or not isinstance(dst, (list, tuple)):
            raise CanvasError("连线需要 from / to 为 [节点id, 端口名]")
        edge: dict[str, Any] = {"id": eid, "from": list(src), "to": list(dst)}
        if raw.get("slot") is not None:
            edge["slot"] = raw["slot"]
        graph["edges"].append(edge)
        return

    if op == "remove_edge":
        eid = str(raw.get("id") or "")
        _find_edge(graph, eid)
        graph["edges"] = [e for e in graph["edges"] if e["id"] != eid]
        return

    if op == "set_slot":
        edge = _find_edge(graph, str(raw.get("id") or ""))
        slot = raw.get("slot")
        if slot is None:
            edge.pop("slot", None)
        else:
            edge["slot"] = slot
        return

    if op == "reorder_port":
        nid = str(raw.get("node") or "")
        port = str(raw.get("port") or "")
        _find_node(graph, nid)
        edges = [e for e in graph["edges"] if e["to"][0] == nid and e["to"][1] == port]
        order = raw.get("edge_ids") if raw.get("edge_ids") is not None else raw.get("order")
        if not isinstance(order, list):
            raise CanvasError("reorder_port 需要 edge_ids 列表")
        cur = {e["id"] for e in edges}
        if len(order) != len(cur) or {str(x) for x in order} != cur:
            raise CanvasError(f"edge_ids 须为端口 {nid}.{port} 现有连线的完整排列")
        by_id = {e["id"]: e for e in edges}
        for i, eid in enumerate(order):
            by_id[str(eid)]["slot"] = i
        return

    if op == "set_group":
        gid = str(raw.get("id") or "").strip()
        if not gid:
            raise CanvasError("缺少节点组 id")
        gr = next((x for x in graph["groups"] if x["id"] == gid), None)
        if gr is None:
            gr = {"id": gid, "title": "", "params": {}}
            graph["groups"].append(gr)
        fields = {}
        if isinstance(raw.get("group"), dict):
            fields.update(copy.deepcopy(raw["group"]))
        fields.update({k: v for k, v in raw.items() if k not in ("op", "group")})
        params = copy.deepcopy(gr.get("params") or {})
        if "params" in fields:
            if fields["params"] is None:
                params = {}
            elif not isinstance(fields["params"], dict):
                raise CanvasError("params 须为对象")
            else:
                params = copy.deepcopy(fields["params"])
        if isinstance(fields.get("set_params"), dict):
            params.update(copy.deepcopy(fields["set_params"]))
        if isinstance(fields.get("unset_params"), list):
            for k in fields["unset_params"]:
                params.pop(str(k), None)
        _merge_entity_fields(gr, fields, skip=("id", "set_params", "unset_params", "params"), removable=("parent", "pos"))
        gr["params"] = params
        return

    if op == "remove_group":
        gid = str(raw.get("id") or "")
        if not any(x["id"] == gid for x in graph["groups"]):
            raise CanvasError(f"节点组不存在: {gid}")
        graph["groups"] = [x for x in graph["groups"] if x["id"] != gid]
        for n in graph["nodes"]:
            if n.get("group") == gid:
                n.pop("group", None)
        for x in graph["groups"]:
            if x.get("parent") == gid:
                x.pop("parent", None)
        return

    raise CanvasError(f"未知操作: {op or '(空)'}")


def apply_ops(
    canvas_id: str,
    owner_id: int | None,
    base_version: int | None,
    ops: list[dict] | None,
    *,
    note: str = "",
    source: str = "human",
    created_by: int | None = None,
    title: str | None = None,
) -> dict:
    """原子应用一批图变更并生成新版本；``base_version`` 不匹配时抛 VersionConflict。"""
    store.init_db()
    row = _canvas_row_or_raise(canvas_id, owner_id)
    cur = int(row["version"])
    if base_version is not None:
        try:
            bv = int(base_version)
        except (TypeError, ValueError):
            raise CanvasError("base_version 须为整数")
        if bv != cur:
            raise VersionConflict(f"版本冲突：当前 v{cur}，提交基于 v{bv}")
    if not isinstance(ops, list):
        raise CanvasError("ops 须为列表")
    g = _norm_graph(json.loads(row["graph_json"]))
    old_contract = (row["contract_id"] or "", row["contract_version"])
    new_contract = old_contract
    new_title: str | None = None
    if title is not None:
        new_title = str(title).strip()[:120] or "未命名画布"
    for i, raw in enumerate(ops):
        if not isinstance(raw, dict):
            raise CanvasError(f"第 {i + 1} 个操作须为对象")
        op = str(raw.get("op") or "").strip()
        try:
            if op == "set_contract":
                cid = str(raw.get("contract_id") or raw.get("id") or "").strip()
                if not cid:
                    new_contract = ("", None)
                else:
                    ver = raw.get("contract_version", raw.get("version"))
                    if ver in (None, ""):
                        ver_i = None
                    else:
                        try:
                            ver_i = int(ver)
                        except (TypeError, ValueError):
                            raise CanvasError("contract_version 须为正整数")
                        if ver_i < 1:
                            raise CanvasError("contract_version 须为正整数")
                    c = load_contract(cid, version=ver_i)
                    new_contract = (c["id"], int(c["version"]))
            elif op == "set_title":
                new_title = str(raw.get("title") or "").strip()[:120] or "未命名画布"
            else:
                _apply_one(g, raw)
        except CanvasError as e:
            raise CanvasError(f"第 {i + 1} 个操作（{op or '?'}）失败: {e}")
    try:
        ng = _norm_graph(g)
    except CanvasError as e:
        raise CanvasError(f"操作应用后的图不合法: {e}")
    old = json.loads(row["graph_json"])
    graph_changed = json.dumps(old, sort_keys=True, ensure_ascii=False) != json.dumps(ng, sort_keys=True, ensure_ascii=False)
    contract_changed = new_contract != old_contract
    if contract_changed:
        with store._db() as conn:
            conn.execute(
                "UPDATE canvases SET contract_id=?, contract_version=? WHERE id=?",
                (new_contract[0], new_contract[1], canvas_id),
            )
    title_changed = new_title is not None and new_title != (row["title"] or "")
    if title_changed:
        with store._db() as conn:
            conn.execute("UPDATE canvases SET title=? WHERE id=?", (new_title, canvas_id))
    force = contract_changed or title_changed
    out = update_graph(
        canvas_id,
        owner_id,
        ng,
        expected_version=cur,
        note=note,
        source=source,
        created_by=created_by,
        force_version=force,
    )
    changed = graph_changed or force
    if changed and ops:
        payload = json.dumps({"ops": ops, "source": source, "note": note or ""}, ensure_ascii=False)
        if len(payload) > 20000:
            payload = json.dumps(
                {"ops_count": len(ops), "truncated": True, "source": source, "note": note or ""},
                ensure_ascii=False,
            )
        with store._db() as conn:
            conn.execute(
                "INSERT INTO canvas_events(canvas_id,version,kind,payload_json,created_at) VALUES(?,?,?,?,?)",
                (canvas_id, out["version"], "ops", payload, _now()),
            )
    out["changed"] = changed
    out["applied"] = len(ops)
    return out


# ---------------------------------------------------------------- 画布 → 模板 / 发布


def save_canvas_as_template(
    canvas_id: str,
    owner_id: int | None,
    name: str,
    *,
    kind: str = "full",
    description: str = "",
    promote: list[dict] | None = None,
    note: str = "",
    created_by: int | None = None,
) -> dict:
    """把当前画布保存为个人模板：资产参数自动剥离为 ``$param``，promote 可把任意参数提升为模板参数。"""
    cv = get_canvas(canvas_id, owner_id)
    g = copy.deepcopy(cv["graph"])
    schema: list[dict] = []
    used: set[str] = set()

    def add_param(base: str, entry: dict) -> str:
        tname = base.strip()
        if not _PARAM_NAME_RE.match(tname):
            tname = re.sub(r"[^A-Za-z0-9_]+", "_", tname).strip("_")[:32] or "p"
            if not _PARAM_NAME_RE.match(tname):
                tname = "p_" + tname
        if tname in used:
            k = 2
            root = tname[:36]
            while f"{root}_{k}" in used:
                k += 1
            tname = f"{root}_{k}"
        used.add(tname)
        entry = dict(entry)
        entry["name"] = tname
        schema.append(entry)
        return tname

    # 1) 节点参数中引用的素材：剥离为无默认值的素材参数，实例化时须重新绑定
    for n in g["nodes"]:
        params = n.get("params") or {}
        for pname, val in list(params.items()):
            if not (isinstance(val, str) and val.startswith("a_")):
                continue
            asset = store.get_asset(val)
            if not asset:
                continue
            if owner_id is not None and int(asset.get("user_id") or 0) != int(owner_id):
                continue
            tname = add_param(
                f"{n['id']}_{pname}",
                {"type": "asset", "required": False, "description": f"节点 {n['id']} 的素材参数 {pname}"},
            )
            params[pname] = f"$param.{tname}"

    # 2) 显式提升为模板参数（可带默认值）
    for p in promote or []:
        if not isinstance(p, dict):
            raise CanvasError("promote 项须为对象")
        nid = str(p.get("node") or "").strip()
        pname = str(p.get("param") or "").strip()
        node = next((n for n in g["nodes"] if n["id"] == nid), None)
        if node is None:
            raise CanvasError(f"promote 引用的节点不存在: {nid}")
        params = node.get("params") or {}
        if pname not in params:
            raise CanvasError(f"节点 {nid} 不存在参数 {pname}")
        original = copy.deepcopy(params[pname])
        entry: dict[str, Any] = {
            "type": str(p.get("type") or "text"),
            "required": bool(p.get("required")),
            "description": str(p.get("description") or ""),
        }
        if "default" in p:
            entry["default"] = p["default"]
        elif not entry["required"] and not (
            isinstance(original, str) and (_GROUP_REF_RE.search(original) or _PLACEHOLDER_RE.search(original))
        ):
            entry["default"] = original
        tname = add_param(str(p.get("name") or f"{nid}_{pname}"), entry)
        params[pname] = f"$param.{tname}"

    return save_template(
        name,
        kind,
        scope="personal",
        owner_id=int(owner_id or 0),
        description=description,
        graph=g,
        params_schema=schema,
        ports=None,
        note=note or f"由画布 {canvas_id} v{cv['version']} 保存",
        created_by=int(created_by if created_by is not None else (owner_id or 0)),
        allow_command=False,
    )


def publish_template(template_id: str, *, actor_id: int = 0, note: str = "") -> dict:
    """把已有模板（个人 / 团队）的最新版本发布为团队模板；团队层禁止命令类能力。"""
    tid = str(template_id or "").strip()
    if not tid:
        raise CanvasError("模板 id 为空")
    with store._db() as conn:
        row = conn.execute("SELECT * FROM templates WHERE id=?", (tid,)).fetchone()
        if not row:
            raise CanvasError(f"模板不存在: {tid}")
        ver = conn.execute(
            "SELECT * FROM template_versions WHERE template_id=? AND version=?",
            (tid, int(row["latest_version"])),
        ).fetchone()
    if not ver:
        raise CanvasError(f"模板版本缺失: {tid}")
    try:
        graph = json.loads(ver["graph_json"])
        params_schema = json.loads(ver["params_schema"] or "[]")
        ports = json.loads(ver["ports_json"] or "{}")
    except json.JSONDecodeError as e:
        raise CanvasError(f"模板数据损坏: {e}")
    return save_template(
        row["name"],
        row["kind"],
        scope="team",
        owner_id=0,
        description=row["description"] or "",
        graph=graph,
        params_schema=params_schema,
        ports=ports,
        note=note or f"由 {row['scope']} 模板 {tid} v{row['latest_version']} 发布",
        created_by=int(actor_id or 0),
        allow_command=False,
    )
