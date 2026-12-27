"""AI 受控画布工具（P4）：读图、增删节点、改参数、连线、编排镜头、运行、存模板与版本对比。

供 oct 通过 ``{"action":"graph","tool":"...","...工具参数":...}`` 调用。所有修改走
``canvas.apply_ops`` 原子生成新版本（``source="ai"``），可被人工审阅 diff 或回滚。

工具：
- list / read：列出或读取画布（含图、校验、脏状态、最近运行）
- create：从模板（或空图）创建画布并绑定到当前任务
- add_node / update_params / remove_node / connect / disconnect：细粒度图编辑
- group_shots：批量建组并把节点归组（编排镜头）
- rebuild_shot：重做某个镜头组（改画面提示词 / 运镜参数 / 组内节点参数）
- run：运行画布（同步或后台）；产物可由 orchestrator 记入素材用于交付
- export：把当前画布存为个人模板
- diff：对比两个版本（节点/连线/参数级差异）
"""
from __future__ import annotations

import json
import re
from typing import Any

from omni import canvas, capabilities, graph_runner, store
from omni.kernel import GRAPH_TOOLS  # noqa: F401  (re-export for callers)


class ToolError(ValueError):
    """画布工具调用参数或前置条件错误（返回给 oct 作为可修正的结果）。"""


# ---------------------------------------------------------------- 通用工具


def _val_brief(val: dict, *, max_errors: int = 8, max_warns: int = 5) -> dict:
    errs = [f for f in val.get("findings") or [] if f.get("level") == "error"]
    warns = [f for f in val.get("findings") or [] if f.get("level") == "warn"]

    def fmt(f: dict) -> str:
        loc = ""
        if f.get("node"):
            loc = f" [节点 {f['node']}]"
        elif f.get("edge"):
            loc = f" [连线 {f['edge']}]"
        elif f.get("group"):
            loc = f" [组 {f['group']}]"
        return f"{f.get('message', '')}{loc}"

    return {
        "ok": bool(val.get("ok")),
        "error_count": len(errs),
        "warn_count": len(warns),
        "errors": [fmt(f) for f in errs[:max_errors]],
        "warns": [fmt(f) for f in warns[:max_warns]],
    }


def _graph_view(g: dict) -> dict:
    nodes = []
    for n in g.get("nodes") or []:
        item: dict[str, Any] = {
            "id": n["id"],
            "title": n.get("title") or "",
            "capability": n.get("capability") or "",
            "params": n.get("params") or {},
        }
        if n.get("group"):
            item["group"] = n["group"]
        if n.get("note"):
            item["note"] = n["note"]
        nodes.append(item)
    edges = []
    for e in g.get("edges") or []:
        item = {"id": e["id"], "from": list(e["from"]), "to": list(e["to"])}
        if e.get("slot") is not None:
            item["slot"] = e["slot"]
        edges.append(item)
    groups = []
    for gr in g.get("groups") or []:
        item = {"id": gr["id"], "title": gr.get("title") or "", "params": gr.get("params") or {}}
        if gr.get("parent"):
            item["parent"] = gr["parent"]
        groups.append(item)
    return {"nodes": nodes, "edges": edges, "groups": groups}


def _run_brief(r: dict) -> dict:
    keys = ("run_id", "status", "version", "scope", "total", "done", "cached", "errors", "blocked", "calls", "tokens")
    out = {k: r.get(k) for k in keys if k in r}
    if r.get("started_at"):
        out["started_at"] = r["started_at"]
    return out


def _validate_for(cv: dict, owner_id: int) -> dict:
    return canvas.validate_graph(
        cv["graph"],
        owner_id=owner_id or None,
        contract=cv["contract_id"] or None,
        contract_version=cv["contract_version"],
    )


def _resolve_canvas(args: dict, state: dict | None, owner_id: int) -> dict:
    cid = str(
        args.get("canvas") or args.get("canvas_id") or ""
    ).strip()
    if not cid and isinstance(state, dict):
        cid = str(state.get("canvas_id") or "").strip()
    if not cid:
        raise ToolError("未指定画布且当前任务未绑定画布：可先用 tool=list 查看，或用 tool=create 创建")
    return canvas.get_canvas(cid, owner_id)


def _apply(
    cid: str,
    owner_id: int,
    base_version: int,
    ops: list[dict],
    *,
    tool: str,
    reason: str,
    note: str = "",
) -> dict:
    label = f"AI: {tool}" + (f" — {reason[:80]}" if reason else "") + (f"（{note[:60]}）" if note else "")
    try:
        res = canvas.apply_ops(
            cid, owner_id, base_version, ops, note=label[:300], source="ai", created_by=owner_id
        )
    except canvas.VersionConflict as e:
        raise ToolError(f"版本冲突，请先 read 最新画布再重试：{e}")
    except canvas.CanvasError as e:
        raise ToolError(str(e))
    return res


def _after(res: dict, extra: dict | None = None) -> dict:
    out: dict[str, Any] = {
        "ok": True,
        "canvas_id": res["id"],
        "version": res["version"],
        "changed": bool(res.get("changed")),
        "validation": _val_brief(res.get("validation") or {}),
    }
    if extra:
        out.update(extra)
    return out


# ---------------------------------------------------------------- 工具实现


def _tool_list(args: dict, owner_id: int, state: dict | None) -> dict:
    limit = args.get("limit") or 20
    try:
        limit = max(1, min(50, int(limit)))
    except (TypeError, ValueError):
        limit = 20
    rows = canvas.list_canvases(owner_id, limit=limit)
    out = []
    for r in rows:
        try:
            g = canvas.get_canvas(r["id"], owner_id)["graph"]
            nc, ec = len(g["nodes"]), len(g["edges"])
        except Exception:
            nc, ec = 0, 0
        out.append(
            {
                "id": r["id"],
                "title": r["title"],
                "version": r["version"],
                "nodes": nc,
                "edges": ec,
                "contract_id": r.get("contract_id") or "",
                "updated_at": r.get("updated_at") or "",
            }
        )
    res: dict[str, Any] = {"ok": True, "canvases": out}
    if isinstance(state, dict) and state.get("canvas_id"):
        res["bound_canvas"] = state["canvas_id"]
    return res


def _tool_read(args: dict, owner_id: int, state: dict | None) -> dict:
    cid = str(args.get("canvas") or args.get("canvas_id") or "").strip()
    if not cid and isinstance(state, dict):
        cid = str(state.get("canvas_id") or "").strip()
    if not cid:
        raise ToolError("未指定画布且当前任务未绑定画布：可先用 tool=list 查看，或用 tool=create 创建")
    ver = args.get("version")
    ver_i = None
    if ver not in (None, ""):
        try:
            ver_i = int(ver)
        except (TypeError, ValueError):
            raise ToolError("version 须为整数")
    cv = canvas.get_canvas(cid, owner_id, version=ver_i)
    val = _validate_for(cv, owner_id)
    out: dict[str, Any] = {
        "ok": True,
        "canvas_id": cv["id"],
        "title": cv["title"],
        "version": cv["version"],
        "current_version": cv["current_version"],
        "contract_id": cv["contract_id"] or "",
        "contract_version": cv["contract_version"],
        "template_id": cv["template_id"] or "",
        "template_version": cv["template_version"],
        "graph": _graph_view(cv["graph"]),
        "validation": _val_brief(val),
        "dirty": [],
    }
    if ver_i is None or ver_i == cv["current_version"]:
        st = graph_runner.canvas_state(cid, owner_id)
        out["dirty"] = st["dirty"]
        out["dirty_reasons"] = st.get("reasons") or {}
        states = {}
        for nid, info in (st.get("nodes") or {}).items():
            last = info.get("last") or {}
            states[nid] = {
                "state": info.get("state"),
                "reason": info.get("reason") or "",
                "last": {
                    k: last.get(k)
                    for k in ("status", "cache_hit", "asset_ids", "error")
                    if k in last
                }
                if last
                else None,
            }
        out["state"] = states
    try:
        runs = graph_runner.list_runs(cid, owner_id, limit=5)
        out["recent_runs"] = [_run_brief(r) for r in runs]
    except Exception:
        out["recent_runs"] = []
    return out


def _tool_create(args: dict, owner_id: int, state: dict | None) -> dict:
    title = str(args.get("title") or "").strip()[:120]
    tpl_ref = str(args.get("template") or "").strip()
    contract_id = str(args.get("contract") or args.get("contract_id") or "").strip()
    if tpl_ref:
        values = args.get("values")
        if values is None:
            values = {}
        if not isinstance(values, dict):
            raise ToolError("values 须为对象（模板参数 → 值）")
        try:
            cv = canvas.create_from_template(
                tpl_ref,
                values,
                owner_id=owner_id,
                title=title or None,
                contract_id=contract_id,
                note=str(args.get("note") or "AI 从模板创建")[:300],
                require_valid=True,
            )
        except canvas.CanvasError as e:
            raise ToolError(str(e))
    else:
        graph = args.get("graph")
        if graph is not None and not isinstance(graph, dict):
            raise ToolError("graph 须为图 JSON 对象")
        try:
            cv = canvas.new_canvas(
                owner_id,
                title or "未命名画布",
                graph,
                contract_id=contract_id,
                note=str(args.get("note") or "AI 创建")[:300],
                source="ai",
                created_by=owner_id,
                require_valid=False,
            )
        except canvas.CanvasError as e:
            raise ToolError(str(e))
    val = cv.get("validation") or _validate_for(cv, owner_id)
    return {
        "ok": True,
        "canvas_id": cv["id"],
        "title": cv["title"],
        "version": cv["version"],
        "created": True,
        "validation": _val_brief(val),
        "graph": _graph_view(cv["graph"]),
    }


def _tool_add_node(args: dict, owner_id: int, state: dict | None) -> dict:
    cv = _resolve_canvas(args, state, owner_id)
    cap_name = str(args.get("capability") or args.get("cap") or "").strip()
    if not cap_name:
        raise ToolError("缺少 capability")
    cap = capabilities.get_capability("component", cap_name)
    if not cap or cap.get("status") != "active":
        raise ToolError(f"组件能力不存在或未启用: {cap_name}")
    params = args.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ToolError("params 须为对象")
    nid = str(args.get("node_id") or args.get("node") or args.get("id") or "").strip()
    existing = {n["id"] for n in cv["graph"]["nodes"]}
    if not nid:
        base = re.sub(r"[^a-z0-9_]+", "_", cap_name.lower()).strip("_")[:24] or "node"
        nid = base
        k = 2
        while nid in existing:
            nid = f"{base}_{k}"
            k += 1
    elif nid in existing:
        raise ToolError(f"节点已存在: {nid}")
    op: dict[str, Any] = {
        "op": "add_node",
        "id": nid,
        "title": str(args.get("title") or cap.get("summary") or cap_name)[:120],
        "capability": cap_name,
        "params": params,
    }
    if args.get("group"):
        op["group"] = str(args["group"]).strip()
    if args.get("note"):
        op["note"] = str(args["note"])[:500]
    res = _apply(
        cv["id"], owner_id, cv["version"], [op],
        tool="add_node", reason=str(args.get("reason") or ""), note=f"{nid} ← {cap_name}",
    )
    return _after(res, {"node_id": nid, "graph": _graph_view(res["graph"])})


def _tool_update_params(args: dict, owner_id: int, state: dict | None) -> dict:
    cv = _resolve_canvas(args, state, owner_id)
    nid = str(args.get("node") or args.get("node_id") or "").strip()
    gid = str(args.get("group") or args.get("group_id") or "").strip()
    if nid and gid:
        raise ToolError("node 与 group 只能指定一个")
    if not nid and not gid:
        raise ToolError("需要 node 或 group")
    params = args.get("params")
    if params is not None and not isinstance(params, dict):
        raise ToolError("params 须为对象")
    unset = args.get("unset") or args.get("unset_params") or []
    if isinstance(unset, str):
        unset = [unset]
    if not isinstance(unset, list):
        raise ToolError("unset 须为参数名列表")
    replace = bool(args.get("replace"))
    ops: list[dict] = []
    if nid:
        op: dict[str, Any] = {"op": "update_node", "id": nid}
        if params is not None:
            if replace:
                op["params"] = params
            else:
                op["set_params"] = params
        if unset:
            op["unset_params"] = [str(x) for x in unset]
        for f in ("title", "note", "capability", "capability_version", "group"):
            if f in args and args[f] is not None:
                op[f] = args[f]
        if len(op) <= 2:
            raise ToolError("没有可更新的字段（params / unset / title / note / capability / group）")
        ops.append(op)
        desc = nid
    else:
        op = {"op": "set_group", "id": gid}
        if params is not None:
            if replace:
                op["params"] = params
            else:
                op["set_params"] = params
        if unset:
            op["unset_params"] = [str(x) for x in unset]
        for f in ("title", "parent", "collapsed"):
            if f in args and args[f] is not None:
                op[f] = args[f]
        if len(op) <= 2:
            raise ToolError("没有可更新的字段（params / unset / title / parent / collapsed）")
        ops.append(op)
        desc = gid
    res = _apply(
        cv["id"], owner_id, cv["version"], ops,
        tool="update_params", reason=str(args.get("reason") or ""), note=desc,
    )
    return _after(res, {"graph": _graph_view(res["graph"])})


def _tool_remove_node(args: dict, owner_id: int, state: dict | None) -> dict:
    cv = _resolve_canvas(args, state, owner_id)
    nid = str(args.get("node") or args.get("node_id") or args.get("id") or "").strip()
    if not nid:
        raise ToolError("缺少 node")
    res = _apply(
        cv["id"], owner_id, cv["version"], [{"op": "remove_node", "id": nid}],
        tool="remove_node", reason=str(args.get("reason") or ""), note=nid,
    )
    return _after(res, {"removed_node": nid, "graph": _graph_view(res["graph"])})


def _parse_end(args: dict, key: str) -> tuple[str, str]:
    v = args.get(key)
    if isinstance(v, (list, tuple)) and len(v) == 2:
        return str(v[0]).strip(), str(v[1]).strip()
    if isinstance(v, str) and "." in v and not args.get(f"{key}_port"):
        nid, port = v.rsplit(".", 1)
        return nid.strip(), port.strip()
    alias = "src" if key == "from" else "dst"
    node = str(args.get(f"{key}_node") or args.get(alias) or v or "").strip()
    port = str(args.get(f"{key}_port") or (args.get("src_port") if key == "from" else args.get("dst_port")) or "").strip()
    if not node or not port:
        raise ToolError(f"连线需要 {key}（[节点, 端口] 或 '{key}':'节点.端口' + {key}_port）")
    return node, port


def _tool_connect(args: dict, owner_id: int, state: dict | None) -> dict:
    cv = _resolve_canvas(args, state, owner_id)
    src_n, src_p = _parse_end(args, "from")
    dst_n, dst_p = _parse_end(args, "to")
    g = cv["graph"]
    nodes = {n["id"]: n for n in g["nodes"]}
    for nid, side in ((src_n, "from"), (dst_n, "to")):
        if nid not in nodes:
            raise ToolError(f"连线 {side} 引用的节点不存在: {nid}")
    # 目标端口若为有序端口且未给 slot，自动接在末尾
    slot = args.get("slot")
    if slot is None:
        dcap = capabilities.get_capability("component", nodes[dst_n]["capability"])
        ordered = False
        if dcap:
            ports = canvas.capability_ports(dcap)
            pd = next((p for p in ports["inputs"] if p["name"] == dst_p), None)
            ordered = bool(pd and pd.get("ordered"))
        if ordered:
            cur = [e for e in g["edges"] if e["to"][0] == dst_n and e["to"][1] == dst_p]
            slots = [e.get("slot") for e in cur if isinstance(e.get("slot"), int)]
            slot = (max(slots) + 1) if slots else (0 if cur and all(e.get("slot") is not None for e in cur) else 0)
            if cur and any(e.get("slot") is None for e in cur):
                slot = max(len(cur), (max(slots) + 1) if slots else 0)
    eid = str(args.get("edge_id") or "").strip() or canvas._next_edge_id(g)
    op: dict[str, Any] = {"op": "add_edge", "id": eid, "from": [src_n, src_p], "to": [dst_n, dst_p]}
    if slot is not None:
        try:
            op["slot"] = int(slot)
        except (TypeError, ValueError):
            raise ToolError("slot 须为非负整数")
    res = _apply(
        cv["id"], owner_id, cv["version"], [op],
        tool="connect", reason=str(args.get("reason") or ""),
        note=f"{src_n}.{src_p} → {dst_n}.{dst_p}",
    )
    return _after(res, {"edge_id": eid, "slot": op.get("slot"), "graph": _graph_view(res["graph"])})


def _tool_disconnect(args: dict, owner_id: int, state: dict | None) -> dict:
    cv = _resolve_canvas(args, state, owner_id)
    eid = str(args.get("edge") or args.get("edge_id") or "").strip()
    targets: list[str] = []
    if eid:
        if not any(e["id"] == eid for e in cv["graph"]["edges"]):
            raise ToolError(f"连线不存在: {eid}")
        targets = [eid]
    else:
        src_n, src_p = _parse_end(args, "from")
        dst_n, dst_p = _parse_end(args, "to")
        for e in cv["graph"]["edges"]:
            if e["from"][0] == src_n and (not src_p or e["from"][1] == src_p) and \
                    e["to"][0] == dst_n and (not dst_p or e["to"][1] == dst_p):
                targets.append(e["id"])
        if not targets:
            raise ToolError("未找到匹配的连线")
    ops = [{"op": "remove_edge", "id": x} for x in targets]
    res = _apply(
        cv["id"], owner_id, cv["version"], ops,
        tool="disconnect", reason=str(args.get("reason") or ""), note=",".join(targets),
    )
    return _after(res, {"removed_edges": targets, "graph": _graph_view(res["graph"])})


def _tool_group_shots(args: dict, owner_id: int, state: dict | None) -> dict:
    cv = _resolve_canvas(args, state, owner_id)
    items = args.get("groups")
    if items is None:
        items = args.get("shots")
    if items is None:
        if args.get("id") or args.get("group"):
            items = [
                {
                    "id": args.get("id") or args.get("group"),
                    "title": args.get("title"),
                    "params": args.get("params"),
                    "members": args.get("members") or args.get("nodes"),
                }
            ]
        else:
            raise ToolError("需要 groups 列表：[{id,title,params,members:[节点id...]}]")
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list) or not items:
        raise ToolError("groups 须为非空列表")
    nodes = {n["id"]: n for n in cv["graph"]["nodes"]}
    ops: list[dict] = []
    group_ids: list[str] = []
    for it in items:
        if not isinstance(it, dict):
            raise ToolError("groups 项须为对象")
        gid = str(it.get("id") or "").strip()
        if not gid:
            raise ToolError("每个组需要 id")
        group_ids.append(gid)
        op: dict[str, Any] = {"op": "set_group", "id": gid}
        if it.get("title") is not None:
            op["title"] = str(it["title"])
        if it.get("params") is not None:
            if not isinstance(it["params"], dict):
                raise ToolError(f"组 {gid} 的 params 须为对象")
            op["set_params"] = it["params"]
        if it.get("parent"):
            op["parent"] = str(it["parent"]).strip()
        if it.get("collapsed") is not None:
            op["collapsed"] = bool(it["collapsed"])
        ops.append(op)
        members = it.get("members")
        if members is None:
            members = it.get("nodes")
        if members is not None:
            if not isinstance(members, list):
                raise ToolError(f"组 {gid} 的 members 须为节点 id 列表")
            for nid in members:
                nid = str(nid)
                if nid not in nodes:
                    raise ToolError(f"组 {gid} 的成员节点不存在: {nid}")
                ops.append({"op": "set_node_group", "id": nid, "group": gid})
    res = _apply(
        cv["id"], owner_id, cv["version"], ops,
        tool="group_shots", reason=str(args.get("reason") or ""), note=",".join(group_ids),
    )
    return _after(res, {"groups": group_ids, "graph": _graph_view(res["graph"])})


def _tool_rebuild_shot(args: dict, owner_id: int, state: dict | None) -> dict:
    cv = _resolve_canvas(args, state, owner_id)
    gid = str(args.get("group") or args.get("group_id") or args.get("shot") or "").strip()
    if not gid:
        raise ToolError("需要 group（镜头组 id）")
    g = cv["graph"]
    if not any(x["id"] == gid for x in g["groups"]):
        raise ToolError(f"节点组不存在: {gid}（可先用 group_shots 建组）")
    members = [n for n in g["nodes"] if n.get("group") == gid]
    if not members:
        raise ToolError(f"节点组 {gid} 没有成员节点")
    ops: list[dict] = []
    prompt = args.get("prompt")
    motion = args.get("motion")
    gparams: dict[str, Any] = {}
    if isinstance(args.get("params"), dict):
        gparams.update(args["params"])
    if not isinstance(args.get("params"), dict) and args.get("params") is not None:
        raise ToolError("params 须为对象")
    if motion is not None:
        gparams["motion"] = motion
    if gparams:
        ops.append({"op": "set_group", "id": gid, "set_params": gparams})
    prompt_nodes: list[str] = []
    if prompt is not None:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ToolError("prompt 须为非空字符串")
        for n in members:
            cap = capabilities.get_capability("component", n["capability"])
            if not cap:
                continue
            ports = canvas.capability_ports(cap)
            is_image_out = any(o.get("type") == "image" for o in ports.get("outputs") or [])
            has_prompt = "prompt" in (n.get("params") or {}) or any(
                i.get("name") == "prompt" for i in ports.get("inputs") or []
            )
            cur = (n.get("params") or {}).get("prompt")
            cur_is_group_ref = isinstance(cur, str) and cur.strip().startswith("$group.")
            if is_image_out and has_prompt and not cur_is_group_ref:
                ops.append({"op": "update_node", "id": n["id"], "set_params": {"prompt": prompt}})
                prompt_nodes.append(n["id"])
        if not prompt_nodes:
            raise ToolError(
                f"组 {gid} 中没有可改 prompt 的图片生成节点；可用 node_params 显式指定节点参数"
            )
    node_params = args.get("node_params")
    if node_params is not None:
        if not isinstance(node_params, dict):
            raise ToolError("node_params 须为 {节点id: {参数: 值}} 对象")
        member_ids = {n["id"] for n in members}
        for nid, pv in node_params.items():
            if nid not in member_ids:
                raise ToolError(f"node_params 引用的节点不在组 {gid} 中: {nid}")
            if not isinstance(pv, dict):
                raise ToolError(f"node_params.{nid} 须为对象")
            ops.append({"op": "update_node", "id": nid, "set_params": pv})
    if "title" in args and args["title"] is not None:
        ops.append({"op": "set_group", "id": gid, "title": str(args["title"])})
    if not ops:
        raise ToolError("没有可应用的修改（可给 prompt / motion / params / node_params / title）")
    res = _apply(
        cv["id"], owner_id, cv["version"], ops,
        tool="rebuild_shot", reason=str(args.get("reason") or ""), note=gid,
    )
    return _after(
        res,
        {"group": gid, "members": [n["id"] for n in members], "prompt_nodes": prompt_nodes,
         "graph": _graph_view(res["graph"])},
    )


def _tool_run(args: dict, owner_id: int, state: dict | None) -> dict:
    cv = _resolve_canvas(args, state, owner_id)
    cid = cv["id"]
    scope = str(args.get("scope") or "dirty").strip().lower()
    if scope not in graph_runner.GRAPH_RUN_SCOPES:
        raise ToolError("scope 须为 dirty / nodes / all")
    node_ids = args.get("node_ids") or args.get("nodes")
    if node_ids is not None and not isinstance(node_ids, list):
        raise ToolError("node_ids 须为列表")
    force = args.get("force", False)
    if not isinstance(force, (bool, list)):
        force = False
    force_nodes = args.get("force_nodes")
    if force_nodes is not None and not isinstance(force_nodes, list):
        force_nodes = None
    kw: dict[str, Any] = {"scope": scope, "node_ids": node_ids, "force": force, "force_nodes": force_nodes}
    for k in ("workers", "max_calls", "budget_tokens"):
        if args.get(k) not in (None, ""):
            try:
                kw[k] = int(args[k])
            except (TypeError, ValueError):
                raise ToolError(f"{k} 须为整数")
    wait = args.get("wait", True)
    if wait is False:
        try:
            res = graph_runner.start_run(cid, owner_id, background=True, created_by=owner_id, **kw)
        except graph_runner.MissingKeyError as e:
            raise ToolError(str(e))
        except graph_runner.CanvasValidationError as e:
            return {"ok": False, "canvas_id": cid, "error": str(e), "validation": _val_brief(e.validation)}
        except canvas.CanvasError as e:
            raise ToolError(str(e))
        return {
            "ok": True, "started": True, "canvas_id": cid, "run": _run_brief(res["run"]),
            "plan": {"targets": res["plan"].get("targets"), "layers": res["plan"].get("layers")},
            "note": "后台运行中；稍后用 tool=read 查看 state/最近运行",
        }
    try:
        res = graph_runner.run_canvas(cid, owner_id, created_by=owner_id, **kw)
    except graph_runner.MissingKeyError as e:
        raise ToolError(str(e) + "（请让用户到配置页填写 API Key）")
    except graph_runner.CanvasValidationError as e:
        return {"ok": False, "canvas_id": cid, "error": str(e), "validation": _val_brief(e.validation)}
    except canvas.CanvasError as e:
        raise ToolError(str(e))
    run = res["run"]
    detail = graph_runner.get_run(cid, run["run_id"], owner_id)
    node_results = []
    for n in detail.get("nodes") or []:
        node_results.append(
            {
                "node_id": n["node_id"],
                "status": n["status"],
                "cache_hit": bool(n.get("cache_hit")),
                "asset_ids": n.get("asset_ids") or [],
                "error": n.get("error") or "",
            }
        )
    # 终端节点（输出未被下游消费）的产物，可供交付
    used = {(e["from"][0], e["from"][1]) for e in cv["graph"]["edges"]}
    latest_assets: dict[str, list[str]] = {}
    for n in detail.get("nodes") or []:
        if n["status"] == "done" and n.get("asset_ids"):
            latest_assets[n["node_id"]] = list(n["asset_ids"])
    outputs = []
    for node in cv["graph"]["nodes"]:
        nid = node["id"]
        aids = latest_assets.get(nid) or []
        if not aids:
            continue
        cap = capabilities.get_capability("component", node["capability"])
        ports = canvas.capability_ports(cap) if cap else {"outputs": [{"name": "out"}]}
        is_terminal = not any((nid, o["name"]) in used for o in ports.get("outputs") or [])
        if not is_terminal:
            continue
        for aid in aids:
            asset = store.get_asset(aid) or {}
            meta = asset.get("meta") or {}
            outputs.append(
                {
                    "node_id": nid,
                    "asset_id": aid,
                    "type": asset.get("type") or "",
                    "filename": meta.get("filename") or "",
                }
            )
    return {
        "ok": run.get("status") == "done",
        "canvas_id": cid,
        "version": run.get("version"),
        "run": _run_brief(run),
        "nodes": node_results,
        "outputs": outputs,
    }


def _tool_export(args: dict, owner_id: int, state: dict | None) -> dict:
    cv = _resolve_canvas(args, state, owner_id)
    name = str(args.get("name") or "").strip()
    if not name:
        raise ToolError("需要模板名称 name")
    kind = str(args.get("kind") or "full").strip().lower()
    if kind not in ("full", "fragment"):
        raise ToolError("kind 须为 full 或 fragment")
    promote = args.get("promote")
    if promote is not None and not isinstance(promote, list):
        raise ToolError("promote 须为列表：[{node,param,name?,type?,required?,default?,description?}]")
    try:
        tpl = canvas.save_canvas_as_template(
            cv["id"], owner_id, name, kind=kind,
            description=str(args.get("description") or "")[:500],
            promote=promote or [],
            note=str(args.get("note") or f"AI 由画布 {cv['id']} v{cv['version']} 保存")[:200],
            created_by=owner_id,
        )
    except canvas.CanvasError as e:
        raise ToolError(str(e))
    return {
        "ok": True,
        "canvas_id": cv["id"],
        "template": {
            "id": tpl["id"], "name": tpl["name"], "kind": tpl["kind"], "scope": tpl["scope"],
            "version": tpl["version"], "params_schema": [
                {"name": p["name"], "required": p.get("required", False)} for p in tpl.get("params_schema") or []
            ],
        },
    }


def _tool_diff(args: dict, owner_id: int, state: dict | None) -> dict:
    cv = _resolve_canvas(args, state, owner_id)
    to_v = args.get("to") if args.get("to") is not None else args.get("to_version")
    from_v = args.get("from") if args.get("from") is not None else args.get("from_version")
    try:
        to_i = int(to_v) if to_v not in (None, "") else int(cv["version"])
        from_i = int(from_v) if from_v not in (None, "") else max(0, to_i - 1)
    except (TypeError, ValueError):
        raise ToolError("from / to 须为整数版本号")
    try:
        diff = canvas.diff_versions(cv["id"], owner_id, from_i, to_i)
    except canvas.CanvasError as e:
        raise ToolError(str(e))
    diff["ok"] = True
    diff["canvas_id"] = cv["id"]
    return diff


_TOOLS = {
    "list": _tool_list,
    "read": _tool_read,
    "create": _tool_create,
    "add_node": _tool_add_node,
    "update_params": _tool_update_params,
    "remove_node": _tool_remove_node,
    "connect": _tool_connect,
    "disconnect": _tool_disconnect,
    "group_shots": _tool_group_shots,
    "rebuild_shot": _tool_rebuild_shot,
    "run": _tool_run,
    "export": _tool_export,
    "diff": _tool_diff,
}


def run_tool(tool: str, args: dict | None, *, owner_id: int = 0, state: dict | None = None) -> dict:
    """执行一个画布工具；所有错误收敛为 ``{ok: False, error}`` 便于 oct 自纠。"""
    tool = str(tool or "").strip().lower()
    if tool not in _TOOLS:
        return {"ok": False, "error": f"未知画布工具: {tool}（可用：{' / '.join(GRAPH_TOOLS)}）"}
    args = args if isinstance(args, dict) else {}
    try:
        return _TOOLS[tool](args, int(owner_id or 0), state)
    except ToolError as e:
        return {"ok": False, "error": str(e)}
    except canvas.CanvasNotFound as e:
        return {"ok": False, "error": f"画布不存在或无权访问: {e}"}
    except canvas.CanvasError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:  # 工具异常不应打断编排循环
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


# ---------------------------------------------------------------- 提示词上下文


def _params_preview(params: dict, limit: int = 90) -> str:
    s = json.dumps(params or {}, ensure_ascii=False)
    return s if len(s) <= limit else s[: limit - 1] + "…"


def prompt_context(st: dict) -> list[str]:
    """为 oct 生成画布区块：当前绑定画布摘要、可用画布/模板、最近工具结果。"""
    lines: list[str] = []
    uid = int(st.get("user_id") or 0)
    cid = str(st.get("canvas_id") or "").strip()
    if cid:
        try:
            cv = canvas.get_canvas(cid, uid)
            val = _validate_for(cv, uid)
            g = cv["graph"]
            lines.append(
                f"当前画布（action=graph 默认作用于它）：{cv['id']}「{cv['title']}」 v{cv['version']}"
                + (f" · 契约 {cv['contract_id']}" if cv["contract_id"] else "")
                + (f" · 模板 {cv['template_id']}@{cv['template_version']}" if cv["template_id"] else "")
            )
            for n in g["nodes"][:30]:
                lines.append(
                    f"- 节点 {n['id']} | {n.get('title') or ''} | {n['capability']}"
                    + (f" | 组 {n['group']}" if n.get("group") else "")
                    + f" | 参数 {_params_preview(n.get('params') or {})}"
                )
            for gr in g["groups"]:
                lines.append(
                    f"- 组 {gr['id']}「{gr.get('title') or ''}」 参数 {_params_preview(gr.get('params') or {})}"
                )
            if g["edges"]:
                es = ", ".join(
                    f"{e['id']}:{e['from'][0]}.{e['from'][1]}→{e['to'][0]}.{e['to'][1]}"
                    + (f"#{e['slot']}" if e.get("slot") is not None else "")
                    for e in g["edges"][:40]
                )
                lines.append("连线：" + es)
            vb = _val_brief(val)
            if vb["ok"]:
                lines.append("当前校验：通过" + (f"（{vb['warn_count']} 条提示）" if vb["warn_count"] else ""))
            else:
                lines.append("当前校验：未通过 — " + "；".join(vb["errors"][:4]))
            try:
                dirty = graph_runner.dirty_nodes(cid, uid)
                if dirty["dirty"]:
                    reasons = "；".join(f"{n}: {r}" for n, r in list(dirty["reasons"].items())[:6])
                    lines.append(f"待重跑节点（{len(dirty['dirty'])}）：" + "、".join(dirty["dirty"][:20]) + f"（{reasons}）")
                else:
                    lines.append("待重跑节点：无")
                runs = graph_runner.list_runs(cid, uid, limit=1)
                if runs:
                    r = runs[0]
                    lines.append(
                        f"最近运行：{r['run_id']} {r.get('status')} 完成 {r.get('done')}/{r.get('total')}"
                        f" 缓存 {r.get('cached')} 新调用 {r.get('calls')} 失败 {r.get('errors')} 阻断 {r.get('blocked')}"
                    )
            except Exception:
                pass
        except Exception as e:
            lines.append(f"当前画布 {cid} 读取失败：{type(e).__name__}: {e}（可能已被删除）")
    try:
        rows = canvas.list_canvases(uid, limit=10)
        if rows:
            lines.append("我的画布（用 action=graph tool=read 查看详情）：")
            for r in rows:
                lines.append(f"- {r['id']} | {r['title']} | v{r['version']}")
        else:
            lines.append("我的画布：无")
    except Exception:
        pass
    try:
        tpls = canvas.list_templates(owner_id=uid)
        if tpls:
            lines.append("可用模板（tool=create 时 template 填 id 或名称）：")
            for t in tpls[:12]:
                extra = ""
                try:
                    full = canvas.get_template(t["id"], owner_id=uid)
                    if full and full.get("params_schema"):
                        ps = []
                        for p in full["params_schema"]:
                            s = p["name"] + ("*" if p.get("required") else "")
                            if "default" in p:
                                s += f"(默认 {str(p['default'])[:20]})"
                            ps.append(s)
                        extra = " | 参数：" + "、".join(ps)
                except Exception:
                    pass
                lines.append(
                    f"- {t['name']}（id: {t['id']}，{t.get('kind')}/{t.get('scope')}）"
                    + (f"：{t['description'][:60]}" if t.get("description") else "") + extra
                )
    except Exception:
        pass
    lines.append(
        "画布工具（action=graph）：tool=read|list|create|add_node|update_params|remove_node|connect|disconnect|"
        "group_shots|rebuild_shot|run|export|diff；编辑生成 source=ai 的新版本，运行付费节点前先征得用户同意。"
    )
    last = st.get("graph_result")
    if last:
        txt = str(last)
        if len(txt) > 6000:
            txt = txt[:6000] + f"…（截断，共 {len(txt)} 字；可用 graph read 获取最新状态）"
        lines.append("最近画布工具结果：\n" + txt)
    return lines
