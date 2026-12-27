"""画布执行器（P2）：拓扑分层、脏传播、内容哈希缓存、失败隔离、预算、逐节点运行记录。

设计见 docs/画布与模板库设计.md §3：

- 触发：只有手动运行（全部脏节点 / 选定节点 / 全部节点），编辑只通过哈希对比体现为“待重跑”，从不自动调用。
- 脏传播：节点定义（能力、版本、参数、组参数、连线与槽位顺序）变化或历史产物缺失 → 该节点及全部下游待重跑。
- 调度：按拓扑分层，层内并行（默认并发 2），层间屏障。
- 缓存：``sha256(能力名 + 能力版本 + 规范化参数 + 各输入资产 sha256 按端口顺序 + 所有者)``；
  命中直接复用历史产物资产，不调用组件。强制重跑绕过缓存。
- 失败隔离：节点失败只阻塞其下游，其它分支继续；错误节点与阻塞节点下次运行自动重试。
- 预算：调用次数与 token 双上限（默认取 ``policy.json`` 的 ``budget``），超限节点被阻断。
- 凭证：始终按画布所有者注入用户级 API Key；缺少 Key 时运行前直接报错，不发起任何请求。
"""
from __future__ import annotations

import concurrent.futures as cf
import copy
import hashlib
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime
from typing import Any

from omni import canvas, capabilities, config as cfg, invoke, store
from omni.canvas import CanvasError, CanvasNotFound

GRAPH_RUN_SCOPES = ("dirty", "nodes", "all")
DEFAULT_MAX_CALLS = 40
DEFAULT_WORKERS = 2

_RUN_SCHEMA = """
CREATE TABLE IF NOT EXISTS canvas_runs (
  run_id TEXT PRIMARY KEY,
  canvas_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  scope TEXT NOT NULL DEFAULT 'dirty',
  force_json TEXT NOT NULL DEFAULT '[]',
  target_json TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'running',
  total INTEGER NOT NULL DEFAULT 0,
  done INTEGER NOT NULL DEFAULT 0,
  cached INTEGER NOT NULL DEFAULT 0,
  errors INTEGER NOT NULL DEFAULT 0,
  blocked INTEGER NOT NULL DEFAULT 0,
  calls INTEGER NOT NULL DEFAULT 0,
  tokens INTEGER NOT NULL DEFAULT 0,
  max_calls INTEGER NOT NULL DEFAULT 0,
  budget_tokens INTEGER NOT NULL DEFAULT 0,
  created_by INTEGER NOT NULL DEFAULT 0,
  error TEXT NOT NULL DEFAULT '',
  meta_json TEXT NOT NULL DEFAULT '{}',
  started_at TEXT NOT NULL DEFAULT '',
  finished_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_canvas_runs ON canvas_runs(canvas_id, started_at DESC);
"""

_GROUP_FULL_RE = re.compile(r"^\$group\.([A-Za-z_][A-Za-z0-9_]*)$")
_GROUP_ANY_RE = re.compile(r"\$group\.([A-Za-z_][A-Za-z0-9_]*)")
_ENV_PH_RE = re.compile(r"\{\{\s*env\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")

_ASSET_SHA_CACHE: dict[str, str] = {}
_ASSET_SHA_LOCK = threading.Lock()
_MAX_SHA_ENTRIES = 4096


class MissingKeyError(CanvasError):
    """运行所需的 API Key 未配置（不发起任何请求）。"""

    def __init__(self, message: str, missing: list[str] | None = None):
        super().__init__(message)
        self.missing = list(missing or [])


class CanvasValidationError(CanvasError):
    """图未通过校验（存在 error 级发现），不能运行。"""

    def __init__(self, message: str, validation: dict | None = None):
        super().__init__(message)
        self.validation = validation or {}


class _NodeError(Exception):
    """节点执行前置条件不满足（如上游无产物、素材缺失）。"""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _iso(ts: float | None) -> str:
    if not ts:
        return _now()
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def _loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (list, dict)):
        return raw
    try:
        val = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return val if isinstance(val, type(default)) else default


def ensure_schema(conn) -> None:
    """建 canvas_runs 表，并给 node_runs 补 local_hash 列（幂等）。"""
    conn.executescript(_RUN_SCHEMA)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(node_runs)").fetchall()}
    if "local_hash" not in cols:
        try:
            conn.execute("ALTER TABLE node_runs ADD COLUMN local_hash TEXT NOT NULL DEFAULT ''")
        except Exception:
            # 并发进程同时迁移时忽略“列已存在”
            pass


# ---------------------------------------------------------------- 拓扑与图工具


def topo_layers(graph: dict, subset: set[str] | None = None) -> list[list[str]]:
    """按拓扑分层；``subset`` 非空时只看子图诱导的层。存在环时抛 CanvasError。"""
    nodes = [n["id"] for n in graph.get("nodes", [])]
    alive = [nid for nid in nodes if subset is None or nid in subset]
    alive_set = set(alive)
    indeg = {nid: 0 for nid in alive}
    adj: dict[str, list[str]] = {nid: [] for nid in alive}
    seen_edges: set[tuple[str, str]] = set()
    for e in graph.get("edges", []):
        s, t = e["from"][0], e["to"][0]
        if s in alive_set and t in alive_set and (s, t) not in seen_edges:
            seen_edges.add((s, t))
            adj[s].append(t)
            indeg[t] += 1
    layers: list[list[str]] = []
    ready = [nid for nid in alive if indeg[nid] == 0]
    visited = 0
    while ready:
        layers.append(ready)
        visited += len(ready)
        nxt: list[str] = []
        for x in ready:
            for y in adj[x]:
                indeg[y] -= 1
                if indeg[y] == 0:
                    nxt.append(y)
        nxt_set = set(nxt)
        ready = [nid for nid in alive if nid in nxt_set]
    if visited < len(alive):
        raise CanvasError("图中存在环，无法执行")
    return layers


def _incoming(graph: dict) -> dict[tuple[str, str], list[tuple[dict, int]]]:
    out: dict[tuple[str, str], list[tuple[dict, int]]] = {}
    for i, e in enumerate(graph.get("edges", [])):
        out.setdefault((e["to"][0], e["to"][1]), []).append((e, i))
    return out


def _sorted_edges(items: list[tuple[dict, int]]) -> list[dict]:
    """有序端口上的入边排序：有槽位的按槽位升序，无槽位的按连线出现顺序排在其后。"""
    return [
        e
        for e, _ in sorted(
            items,
            key=lambda t: (t[0].get("slot") is None, t[0].get("slot") or 0, t[1]),
        )
    ]


def _group_chain(groups: dict[str, dict], gid: str) -> list[dict]:
    chain: list[dict] = []
    seen: set[str] = set()
    cur = gid or ""
    while cur and cur in groups and cur not in seen:
        seen.add(cur)
        chain.append(groups[cur])
        cur = groups[cur].get("parent") or ""
    return chain


def _group_value(groups: dict[str, dict], gid: str, name: str) -> tuple[Any, bool]:
    for gr in _group_chain(groups, gid):
        params = gr.get("params") or {}
        if name in params:
            return params[name], True
    return None, False


def resolve_params(node: dict, groups: dict[str, dict]) -> dict:
    """把节点参数中的 ``$group.x`` 解析为所在组（含祖先组）的参数值；整串占位保留原类型。"""
    gid = node.get("group") or ""

    def subst(v: Any) -> Any:
        if isinstance(v, str):
            m = _GROUP_FULL_RE.match(v.strip())
            if m:
                val, ok = _group_value(groups, gid, m.group(1))
                return copy.deepcopy(val) if ok else v

            def rep(mt: re.Match) -> str:
                val, ok = _group_value(groups, gid, mt.group(1))
                if not ok:
                    return mt.group(0)
                if isinstance(val, (dict, list)):
                    return json.dumps(val, ensure_ascii=False)
                return str(val)

            return _GROUP_ANY_RE.sub(rep, v)
        if isinstance(v, list):
            return [subst(x) for x in v]
        if isinstance(v, dict):
            return {k: subst(x) for k, x in v.items()}
        return v

    return subst(copy.deepcopy(node.get("params") or {}))


def _scan_asset_refs(obj: Any) -> list[str]:
    """收集参数里引用的、当前仍存在的素材 ID（排序后用于签名：素材被删会改变签名）。"""
    found: set[str] = set()

    def walk(v: Any) -> None:
        if isinstance(v, str):
            s = v.strip()
            if s.startswith("a_") and len(s) <= 24 and s not in found and store.get_asset(s):
                found.add(s)
        elif isinstance(v, list):
            for x in v:
                walk(x)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)

    walk(obj)
    return sorted(found)


def _asset_sha(aid: str) -> str:
    with _ASSET_SHA_LOCK:
        sha = _ASSET_SHA_CACHE.get(aid)
    if sha:
        return sha
    try:
        data = store.asset_bytes(aid)
    except KeyError:
        raise _NodeError(f"素材不存在: {aid}")
    sha = hashlib.sha256(data).hexdigest()
    with _ASSET_SHA_LOCK:
        if len(_ASSET_SHA_CACHE) > _MAX_SHA_ENTRIES:
            _ASSET_SHA_CACHE.clear()
        _ASSET_SHA_CACHE[aid] = sha
    return sha


def _outputs_exist(asset_ids: list[str]) -> bool:
    if not asset_ids:
        return False
    return all(store.get_asset(a) is not None for a in asset_ids)


def local_signature(
    node: dict,
    graph: dict,
    cap: dict,
    ports: dict,
    incoming: dict[tuple[str, str], list[tuple[dict, int]]],
    owner_id: int,
) -> str:
    """节点“自身定义”签名：能力与版本、解析后的参数、组参数链、入边与槽位顺序、引用素材存在性。"""
    groups = {gr["id"]: gr for gr in graph.get("groups", [])}
    inc: dict[str, list[dict]] = {}
    for p in ports["inputs"]:
        edges = _sorted_edges(incoming.get((node["id"], p["name"])) or [])
        if edges:
            inc[p["name"]] = [
                {"from": e["from"], "slot": e.get("slot"), "id": e["id"]} for e in edges
            ]
    # 只纳入节点参数实际引用到的组参数：改别的组参数不应把无关节点标脏
    refs: set[str] = set()

    def _collect(v: Any) -> None:
        if isinstance(v, str):
            refs.update(_GROUP_ANY_RE.findall(v))
        elif isinstance(v, list):
            for x in v:
                _collect(x)
        elif isinstance(v, dict):
            for x in v.values():
                _collect(x)

    _collect(node.get("params") or {})
    group_params: dict[str, Any] = {}
    for name in sorted(refs):
        val, ok = _group_value(groups, node.get("group") or "", name)
        group_params[name] = copy.deepcopy(val) if ok else None
    resolved = resolve_params(node, groups)
    doc = {
        "capability": node["capability"],
        "capability_version": cap.get("version"),
        "params": resolved,
        "group_params": group_params,
        "incoming": inc,
        "asset_refs": _scan_asset_refs(resolved) + _scan_asset_refs(group_params),
        "owner_id": int(owner_id or 0),
    }
    raw = json.dumps(doc, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 脏分析与运行计划


def _last_success(canvas_id: str) -> dict[str, dict]:
    """每个节点最近一次成功运行记录（按 seq 升序覆盖，保留最新）。"""
    with store._db() as conn:
        rows = conn.execute(
            "SELECT node_id, local_hash, inputs_hash, asset_ids, seq FROM node_runs"
            " WHERE canvas_id=? AND status='done' ORDER BY seq ASC",
            (canvas_id,),
        ).fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        aids = _loads(r["asset_ids"], [])
        out[r["node_id"]] = {
            "local_hash": r["local_hash"] or "",
            "inputs_hash": r["inputs_hash"] or "",
            "asset_ids": [str(a) for a in aids],
            "seq": r["seq"],
        }
    return out


def _plan(
    cv: dict,
    owner_id: int,
    *,
    scope: str = "dirty",
    node_ids: list[str] | None = None,
    force: Any = False,
    allow_cycle: bool = False,
) -> dict:
    if scope not in GRAPH_RUN_SCOPES:
        raise CanvasError(f"不支持的运行范围: {scope}")
    g = cv["graph"]
    nodes = {n["id"]: n for n in g["nodes"]}
    groups = {gr["id"]: gr for gr in g.get("groups", [])}
    incoming = _incoming(g)
    cyclic = False
    try:
        order = [nid for layer in topo_layers(g) for nid in layer]
    except CanvasError:
        if not allow_cycle:
            raise
        cyclic = True
        order = [n["id"] for n in g["nodes"]]
    last = _last_success(cv["id"])
    caps: dict[str, dict | None] = {}
    ports: dict[str, dict | None] = {}
    dirty: dict[str, bool] = {}
    reasons: dict[str, str] = {}
    for nid in order:
        node = nodes[nid]
        cap = capabilities.get_capability("component", node["capability"])
        if not cap or cap.get("status") != "active":
            caps[nid] = None
            ports[nid] = None
            dirty[nid] = True
            reasons[nid] = "引用的能力不存在或已停用"
            continue
        caps[nid] = cap
        pt = canvas.capability_ports(cap)
        ports[nid] = pt
        sig = local_signature(node, g, cap, pt, incoming, owner_id)
        rec = last.get(nid)
        own = False
        why = ""
        if rec is None:
            own, why = True, "从未成功运行"
        elif rec.get("local_hash") != sig:
            own, why = True, "节点参数、连线、组参数或能力版本有变化"
        elif not _outputs_exist(rec.get("asset_ids") or []):
            own, why = True, "历史产物素材缺失"
        if own:
            dirty[nid] = True
            reasons[nid] = why
        else:
            dirty[nid] = False
    if cyclic:
        # 草稿图存在环：无法分层，整图视为待修（仅供状态展示；运行会被校验拦截）
        for nid in order:
            dirty[nid] = True
            reasons[nid] = "图存在环，需先修正"
    else:
        # 脏向全部下游传播
        for nid in order:
            if dirty.get(nid):
                continue
            for e in g.get("edges", []):
                if e["to"][0] == nid and dirty.get(e["from"][0]):
                    dirty[nid] = True
                    reasons[nid] = f"上游节点 {e['from'][0]} 待重跑"
                    break
    dirty_list = [nid for nid in order if dirty.get(nid)]
    if scope == "nodes":
        ids = [str(x).strip() for x in (node_ids or []) if str(x).strip()]
        if not ids:
            raise CanvasError("scope=nodes 时 node_ids 不能为空")
        for nid in ids:
            if nid not in nodes:
                raise CanvasError(f"节点不存在: {nid}")
        targets_set = set(ids)
    elif scope == "all":
        targets_set = set(order)
    else:
        targets_set = set(dirty_list)
    targets = [nid for nid in order if nid in targets_set]
    layers = [] if cyclic else topo_layers(g, subset=targets_set)
    if force is True:
        force_set = set(targets)
    elif isinstance(force, (list, tuple, set)):
        force_set = {str(x) for x in force if str(x) in targets_set}
    else:
        force_set = set()
    return {
        "canvas_id": cv["id"],
        "title": cv.get("title") or "",
        "version": cv["version"],
        "scope": scope,
        "targets": targets,
        "layers": layers,
        "dirty": dirty_list,
        "dirty_reasons": {nid: reasons.get(nid, "") for nid in dirty_list},
        "force": sorted(force_set),
        "skipped": [nid for nid in order if nid not in targets_set],
        "caps": caps,
        "ports": ports,
        "groups": groups,
        "incoming": incoming,
        "node_ids_all": order,
    }


def public_plan(plan: dict) -> dict:
    return {
        "canvas_id": plan["canvas_id"],
        "title": plan["title"],
        "version": plan["version"],
        "scope": plan["scope"],
        "targets": list(plan["targets"]),
        "layers": [list(x) for x in plan["layers"]],
        "dirty": list(plan["dirty"]),
        "dirty_reasons": dict(plan["dirty_reasons"]),
        "force": list(plan["force"]),
        "skipped": list(plan["skipped"]),
    }


def plan_run(
    canvas_id: str,
    owner_id: int = 0,
    *,
    scope: str = "dirty",
    node_ids: list[str] | None = None,
    force: Any = False,
    version: int | None = None,
) -> dict:
    """计算运行计划（不执行）：目标节点、分层、待重跑原因。"""
    store.init_db()
    cv = canvas.get_canvas(canvas_id, int(owner_id or 0), version=version)
    plan = _plan(cv, int(owner_id or 0), scope=scope, node_ids=node_ids, force=force)
    return public_plan(plan)


def dirty_nodes(canvas_id: str, owner_id: int = 0, *, version: int | None = None) -> dict:
    """只算脏集合：``{dirty: [...], reasons: {...}}``。"""
    store.init_db()
    cv = canvas.get_canvas(canvas_id, int(owner_id or 0), version=version)
    plan = _plan(cv, int(owner_id or 0), scope="dirty")
    return {"dirty": plan["dirty"], "reasons": plan["dirty_reasons"]}


def canvas_state(canvas_id: str, owner_id: int = 0, *, version: int | None = None) -> dict:
    """画布逐节点状态（供界面着色）：dirty / error / blocked / done / idle 与最近一次运行记录。"""
    store.init_db()
    owner = int(owner_id or 0)
    cv = canvas.get_canvas(canvas_id, owner, version=version)
    plan = _plan(cv, owner, scope="dirty", allow_cycle=True)
    dirty_set = set(plan["dirty"])
    with store._db() as conn:
        rows = conn.execute(
            "SELECT * FROM node_runs WHERE canvas_id=? ORDER BY seq ASC", (canvas_id,)
        ).fetchall()
    latest: dict[str, dict] = {}
    for r in rows:
        d = dict(r)
        d["asset_ids"] = _loads(d.get("asset_ids"), [])
        d["usage"] = _loads(d.get("usage_json"), {})
        d.pop("usage_json", None)
        d.pop("local_hash", None)
        latest[r["node_id"]] = d
    states: dict[str, dict] = {}
    for n in cv["graph"]["nodes"]:
        nid = n["id"]
        rec = latest.get(nid)
        if nid in dirty_set:
            st = "dirty"
            if rec and rec["status"] == "error":
                st = "error"
            elif rec and rec["status"] == "blocked":
                st = "blocked"
        else:
            st = "done" if rec and rec["status"] == "done" else "idle"
        states[nid] = {
            "state": st,
            "reason": plan["dirty_reasons"].get(nid, ""),
            "last": rec,
        }
    return {"dirty": plan["dirty"], "reasons": plan["dirty_reasons"], "nodes": states}


# ---------------------------------------------------------------- 凭证预检


def missing_keys(plan: dict, owner_id: int) -> list[str]:
    """待运行节点引用的 ``{{env.X}}`` 若在当前用户运行环境里缺失，返回变量名列表。"""
    env = invoke._runtime_env(int(owner_id or 0))
    need: set[str] = set()
    for nid in plan["targets"]:
        cap = plan["caps"].get(nid)
        if not cap:
            continue
        blob = json.dumps(cap.get("spec") or {}, ensure_ascii=False) + "\n" + str(cap.get("body") or "")
        for var in _ENV_PH_RE.findall(blob):
            need.add(var)
    return sorted(v for v in need if not env.get(v))


# ---------------------------------------------------------------- 参数装配与缓存键


def _port_value(aid: str, port: dict, spec: dict) -> Any:
    """一条入边传什么：素材类输入传素材 ID；文本资产流入文本类端口时传文本内容。"""
    bind = port.get("bind") or port["name"]
    asset = store.get_asset(aid)
    if not asset:
        raise _NodeError(f"素材不存在: {aid}")
    atype = str(asset.get("type") or "")
    ptype = str(port.get("type") or "any")
    if "." in bind:
        # 组装 JSON 对象（如 manifest.videos），元素一般是素材 ID
        if atype == "text" and ptype in ("text", "json"):
            return store.asset_text(aid)
        return aid
    decl = (spec.get("inputs") or {}).get(bind) or {}
    if isinstance(decl, dict) and decl.get("type") == "asset":
        return aid
    if atype == "text" and ptype in ("text", "json", "any"):
        return store.asset_text(aid)
    return aid


def _build_call(
    node: dict,
    graph: dict,
    groups: dict[str, dict],
    cap: dict,
    ports: dict,
    incoming: dict[tuple[str, str], list[tuple[dict, int]]],
    outputs: dict[str, str],
    owner_id: int,
) -> tuple[dict, str]:
    """装配组件调用参数并计算内容哈希（能力 + 版本 + 参数 + 端口输入资产 sha256 有序 + 所有者）。"""
    params = resolve_params(node, groups)
    args: dict[str, Any] = dict(params)
    spec = cap.get("spec") or {}
    nested: dict[str, dict] = {}
    bindings: dict[str, dict] = {}
    for p in ports["inputs"]:
        edges = _sorted_edges(incoming.get((node["id"], p["name"])) or [])
        if not edges:
            continue
        vals: list[Any] = []
        doc_vals: list[dict] = []
        for e in edges:
            src = e["from"][0]
            aid = outputs.get(src) or ""
            if not aid or not store.get_asset(aid):
                raise _NodeError(f"上游节点 {src} 尚未产出可用素材")
            src_asset = store.get_asset(aid) or {}
            vals.append(_port_value(aid, p, spec))
            doc_vals.append({"sha256": _asset_sha(aid), "type": str(src_asset.get("type") or "")})
        bind = p.get("bind") or p["name"]
        multiple = bool(p.get("ordered") or p.get("list"))
        value: Any = vals if multiple else vals[0]
        if "." in bind:
            top, sub = bind.split(".", 1)
            nested.setdefault(top, {})[sub] = value
        else:
            args[bind] = value
        bindings[p["name"]] = {"bind": bind, "ordered": multiple, "values": doc_vals}
    for top, sub_map in nested.items():
        base = args.get(top)
        if isinstance(base, str) and base.strip().startswith("{"):
            try:
                base = json.loads(base)
            except ValueError:
                base = None
        base = dict(base) if isinstance(base, dict) else {}
        base.update(sub_map)
        args[top] = base
    doc = {
        "capability": cap.get("name"),
        "capability_version": cap.get("version"),
        "params": params,
        "bindings": bindings,
        "owner_id": int(owner_id or 0),
    }
    raw = json.dumps(doc, sort_keys=True, ensure_ascii=False, default=str)
    return args, hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _find_cache(canvas_id: str, node_id: str, inputs_hash: str) -> list[str] | None:
    """按内容哈希找历史成功产物；产物素材须仍存在。"""
    with store._db() as conn:
        rows = conn.execute(
            "SELECT asset_ids FROM node_runs WHERE canvas_id=? AND node_id=? AND inputs_hash=?"
            " AND status='done' ORDER BY seq DESC",
            (canvas_id, node_id, inputs_hash),
        ).fetchall()
    for r in rows:
        aids = [str(a) for a in _loads(r["asset_ids"], [])]
        if _outputs_exist(aids):
            return aids
    return None


# ---------------------------------------------------------------- 执行


def _budget_limits() -> tuple[int, int]:
    try:
        policy = cfg.load_policy()
    except Exception:
        policy = {}
    budget = policy.get("budget") if isinstance(policy, dict) else {}
    budget = budget if isinstance(budget, dict) else {}
    try:
        max_calls = int(budget.get("max_calls_per_run") or DEFAULT_MAX_CALLS)
    except (TypeError, ValueError):
        max_calls = DEFAULT_MAX_CALLS
    try:
        tokens = int(budget.get("default_tokens") or 0)
    except (TypeError, ValueError):
        tokens = 0
    return max_calls, tokens


def start_run(
    canvas_id: str,
    owner_id: int = 0,
    *,
    scope: str = "dirty",
    node_ids: list[str] | None = None,
    force: Any = False,
    force_nodes: list[str] | None = None,
    workers: int | None = None,
    budget_tokens: int | None = None,
    max_calls: int | None = None,
    version: int | None = None,
    created_by: int | None = None,
    background: bool = True,
) -> dict:
    """启动一次运行。``background=True`` 时立即返回（状态 running），否则执行完再返回。"""
    store.init_db()
    owner = int(owner_id or 0)
    cv = canvas.get_canvas(canvas_id, owner, version=version)
    val = canvas.validate_graph(
        cv["graph"],
        owner_id=owner or None,
        contract=cv["contract_id"] or None,
        contract_version=cv["contract_version"],
    )
    if not val["ok"]:
        msgs = "；".join(f["message"] for f in val["findings"] if f["level"] == "error")[:500]
        raise CanvasValidationError("校验未通过，不能运行: " + msgs, val)
    plan = _plan(cv, owner, scope=scope, node_ids=node_ids, force=force)
    missing = missing_keys(plan, owner)
    if missing:
        raise MissingKeyError(
            "尚未配置 API Key（" + "、".join(missing) + "），请先到「配置」页添加", missing
        )
    force_set = set(plan["force"])
    if force_nodes:
        force_set.update(str(x) for x in force_nodes if str(x) in set(plan["targets"]))
    plan["force"] = sorted(force_set)

    default_calls, default_tokens = _budget_limits()
    max_calls_v = int(max_calls) if max_calls not in (None, "") else default_calls
    tokens_v = int(budget_tokens) if budget_tokens not in (None, "") else default_tokens
    worker_v = int(workers) if workers not in (None, "", 0) else int(
        os.environ.get("OMNI_CANVAS_WORKERS") or DEFAULT_WORKERS
    )
    worker_v = max(1, min(8, worker_v))

    run_id = f"run_{uuid.uuid4().hex[:10]}"
    now = _now()
    meta = {"workers": worker_v, "max_calls": max_calls_v, "budget_tokens": tokens_v}
    with store._db() as conn:
        conn.execute(
            "INSERT INTO canvas_runs(run_id,canvas_id,version,scope,force_json,target_json,status,total,"
            "max_calls,budget_tokens,created_by,meta_json,started_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                run_id,
                canvas_id,
                cv["version"],
                scope,
                json.dumps(sorted(force_set), ensure_ascii=False),
                json.dumps(plan["targets"], ensure_ascii=False),
                "running",
                len(plan["targets"]),
                max_calls_v,
                tokens_v,
                int(created_by if created_by is not None else owner),
                json.dumps(meta, ensure_ascii=False),
                now,
            ),
        )
    args = (run_id, canvas_id, owner, cv, plan, force_set, worker_v, max_calls_v, tokens_v)
    if background:
        threading.Thread(target=_execute_run, args=args, daemon=True).start()
        return {"run": get_run(canvas_id, run_id, owner)["run"], "plan": public_plan(plan)}
    _execute_run(*args)
    return {"run": get_run(canvas_id, run_id, owner)["run"], "plan": public_plan(plan)}


def run_canvas(canvas_id: str, owner_id: int = 0, **kwargs: Any) -> dict:
    """同步运行（执行完才返回），供 CLI / 测试使用。"""
    kwargs["background"] = False
    return start_run(canvas_id, owner_id, **kwargs)


def _outputs_for_run(plan: dict, cv: dict, owner: int) -> dict[str, str]:
    """非目标节点（作为外部上游）的输出：取最近一次成功运行的产物资产。"""
    target_set = set(plan["targets"])
    outputs: dict[str, str] = {}
    for nid, rec in _last_success(cv["id"]).items():
        if nid in target_set:
            continue
        aids = rec.get("asset_ids") or []
        if aids and store.get_asset(aids[0]):
            outputs[nid] = aids[0]
    return outputs


def _execute_run(
    run_id: str,
    canvas_id: str,
    owner: int,
    cv: dict,
    plan: dict,
    force_set: set[str],
    workers: int,
    max_calls: int,
    budget_tokens: int,
) -> None:
    g = cv["graph"]
    nodes = {n["id"]: n for n in g["nodes"]}
    targets = plan["targets"]
    targets_set = set(targets)
    incoming = plan["incoming"]
    upstreams: dict[str, list[str]] = {nid: [] for nid in targets}
    for e in g.get("edges", []):
        dst, src = e["to"][0], e["from"][0]
        if dst in targets_set and src not in upstreams[dst]:
            upstreams[dst].append(src)
    outputs = _outputs_for_run(plan, cv, owner)
    status_map: dict[str, str] = {}
    budget = {"calls": 0, "tokens": 0}
    lock = threading.Lock()

    def record(
        nid: str,
        status: str,
        *,
        cache_hit: int = 0,
        inputs_hash: str = "",
        local_hash: str = "",
        asset_ids: list[str] | None = None,
        usage: dict | None = None,
        error: str = "",
        started: float | None = None,
    ) -> None:
        now = _now()
        with store._db() as conn:
            conn.execute(
                "INSERT INTO node_runs(canvas_id,version,run_id,node_id,status,cache_hit,inputs_hash,"
                "local_hash,asset_ids,usage_json,error,started_at,finished_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    canvas_id,
                    cv["version"],
                    run_id,
                    nid,
                    status,
                    int(cache_hit),
                    inputs_hash,
                    local_hash or "",
                    json.dumps(asset_ids or [], ensure_ascii=False),
                    json.dumps(usage or {}, ensure_ascii=False),
                    (error or "")[:2000],
                    _iso(started) if started else now,
                    now,
                ),
            )
        status_map[nid] = status

    def run_one(nid: str) -> None:
        node = nodes[nid]
        cap = plan["caps"].get(nid)
        ports = plan["ports"].get(nid)
        if not cap or not ports:
            record(nid, "error", error=f"能力不存在或已停用: {node['capability']}")
            return
        for src in upstreams.get(nid, []):
            if status_map.get(src) in ("error", "blocked"):
                record(nid, "blocked", error=f"上游节点 {src} 未成功，已阻断")
                return
        local_sig = local_signature(node, g, cap, ports, incoming, owner)
        try:
            args, inputs_hash = _build_call(
                node, g, plan["groups"], cap, ports, incoming, outputs, owner
            )
        except _NodeError as e:
            record(nid, "blocked", error=str(e), local_hash=local_sig)
            return
        except Exception as e:  # 参数装配异常按节点失败处理
            record(nid, "error", error=f"{type(e).__name__}: {e}", local_hash=local_sig)
            return
        if nid not in force_set:
            hit = _find_cache(canvas_id, nid, inputs_hash)
            if hit:
                outputs[nid] = hit[0]
                record(
                    nid,
                    "done",
                    cache_hit=1,
                    inputs_hash=inputs_hash,
                    local_hash=local_sig,
                    asset_ids=hit,
                    usage={"cached": True},
                )
                return
        # 预算闸门：先记账再调用，超限则阻断该节点（其下游随上游阻断）
        over = ""
        with lock:
            if budget_tokens and budget["tokens"] >= budget_tokens:
                over = f"本次运行已用 token 达上限 {budget_tokens}，已阻断"
            elif max_calls and budget["calls"] + 1 > max_calls:
                over = f"本次运行调用次数已达上限 {max_calls}，已阻断"
            else:
                budget["calls"] += 1
        if over:
            record(nid, "blocked", error=over, inputs_hash=inputs_hash, local_hash=local_sig)
            return
        t0 = time.time()
        try:
            res = invoke.invoke_component(
                cap,
                args,
                task_id=f"canvas:{canvas_id}:{run_id}",
                meta_extra={"canvas_id": canvas_id, "run_id": run_id, "node_id": nid},
                user_id=owner,
            )
        except Exception as e:
            msg = str(e) if isinstance(e, invoke.InvokeError) else f"{type(e).__name__}: {e}"
            record(
                nid,
                "error",
                error=msg,
                inputs_hash=inputs_hash,
                local_hash=local_sig,
                started=t0,
            )
            return
        tokens = 0
        usage_raw = res.get("usage") if isinstance(res, dict) else None
        if isinstance(usage_raw, dict):
            try:
                tokens = int(usage_raw.get("total_tokens") or usage_raw.get("tokens") or 0)
            except (TypeError, ValueError):
                tokens = 0
        if tokens:
            with lock:
                budget["tokens"] += tokens
        aid = str(res.get("asset_id") or "")
        if not aid or not store.get_asset(aid):
            text = str(res.get("text") or "")
            aid = store.put_asset(
                text,
                type="text",
                source="ai",
                state="已生成",
                meta={
                    "kind": "node_output",
                    "title": node.get("title") or nid,
                    "filename": f"{nid}.txt",
                    "canvas_id": canvas_id,
                    "run_id": run_id,
                    "node_id": nid,
                },
                user_id=owner,
            )
        outputs[nid] = aid
        usage_rec: dict = {
            "tokens": tokens,
            "duration_ms": int(res.get("duration_ms") or 0),
            "calls": 1,
        }
        mdl = str(args.get("model") or "").strip() if isinstance(args, dict) else ""
        if mdl:
            usage_rec["model"] = mdl
        record(
            nid,
            "done",
            cache_hit=0,
            inputs_hash=inputs_hash,
            local_hash=local_sig,
            asset_ids=[aid],
            usage=usage_rec,
            started=t0,
        )

    def refresh(status: str | None = None, error: str = "", finished: bool = False) -> dict:
        with store._db() as conn:
            rows = conn.execute(
                "SELECT status, cache_hit FROM node_runs WHERE run_id=?", (run_id,)
            ).fetchall()
            done = sum(1 for r in rows if r["status"] == "done")
            cached = sum(1 for r in rows if r["status"] == "done" and r["cache_hit"])
            errors = sum(1 for r in rows if r["status"] == "error")
            blocked = sum(1 for r in rows if r["status"] == "blocked")
            calls = done - cached
            st = status
            if st is None:
                st = "done" if (errors == 0 and blocked == 0) else ("partial" if done > 0 else "failed")
            sql = (
                "UPDATE canvas_runs SET status=?, done=?, cached=?, errors=?, blocked=?, calls=?, tokens=?"
            )
            params: list[Any] = [st, done, cached, errors, blocked, calls, budget["tokens"]]
            if error:
                sql += ", error=?"
                params.append(error[:1000])
            if finished:
                sql += ", finished_at=?"
                params.append(_now())
            sql += " WHERE run_id=?"
            params.append(run_id)
            conn.execute(sql, params)
        return {"status": st, "done": done, "cached": cached, "errors": errors, "blocked": blocked}

    try:
        for layer in plan["layers"]:
            if not layer:
                continue
            if workers <= 1 or len(layer) == 1:
                for nid in layer:
                    run_one(nid)
            else:
                with cf.ThreadPoolExecutor(max_workers=min(workers, len(layer))) as ex:
                    futs = {ex.submit(run_one, nid): nid for nid in layer}
                    for f in cf.as_completed(futs):
                        nid = futs[f]
                        try:
                            f.result()
                        except Exception as e:  # run_one 内部已尽量兜底
                            if status_map.get(nid) is None:
                                try:
                                    record(nid, "error", error=f"{type(e).__name__}: {e}")
                                except Exception:
                                    print(f"[canvas] 记录节点失败: {nid}: {e}")
            # 仅更新进度计数，运行状态在全部层执行完之前必须保持 running
            refresh(status="running")
        refresh(finished=True)
    except Exception as e:  # 执行器自身异常：整次运行标记失败
        try:
            refresh(status="failed", error=f"{type(e).__name__}: {e}", finished=True)
        except Exception:
            print(f"[canvas] 运行收尾失败: {run_id}: {e}")


# ---------------------------------------------------------------- 运行查询


def _run_row(r: Any) -> dict:
    d = dict(r)
    d["force"] = _loads(d.pop("force_json", "[]"), [])
    d["targets"] = _loads(d.pop("target_json", "[]"), [])
    d["meta"] = _loads(d.pop("meta_json", "{}"), {})
    return d


def _node_row(r: Any) -> dict:
    d = dict(r)
    d["asset_ids"] = _loads(d.pop("asset_ids", "[]"), [])
    d["usage"] = _loads(d.pop("usage_json", "{}"), {})
    d.pop("local_hash", None)
    return d


def list_runs(canvas_id: str, owner_id: int = 0, limit: int = 20) -> list[dict]:
    canvas.get_canvas(canvas_id, int(owner_id or 0))
    with store._db() as conn:
        rows = conn.execute(
            "SELECT * FROM canvas_runs WHERE canvas_id=? ORDER BY started_at DESC, run_id DESC LIMIT ?",
            (canvas_id, int(limit)),
        ).fetchall()
    return [_run_row(r) for r in rows]


def get_run(canvas_id: str, run_id: str, owner_id: int = 0) -> dict:
    canvas.get_canvas(canvas_id, int(owner_id or 0))
    with store._db() as conn:
        rr = conn.execute(
            "SELECT * FROM canvas_runs WHERE run_id=? AND canvas_id=?", (run_id, canvas_id)
        ).fetchone()
        if not rr:
            raise CanvasNotFound(f"运行不存在: {run_id}")
        nrs = conn.execute(
            "SELECT * FROM node_runs WHERE run_id=? ORDER BY seq ASC", (run_id,)
        ).fetchall()
    return {"run": _run_row(rr), "nodes": [_node_row(r) for r in nrs]}
