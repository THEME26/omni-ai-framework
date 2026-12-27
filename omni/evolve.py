"""自我进化：OMNI 对自身组件拥有修改权限，候选走 fork → 门禁 → 合并通道。

对象与通道：
- 配置级（skill、mcp、component、pattern）：模型生成候选，结构校验通过即登记为 active
  （pattern 写入 pattern 表，同名默认加后缀，明确要求修订才覆盖并保留回滚正文）。
- 源码级（kernel）：在 git worktree fork 内以工具循环自主修改仓库任意文件（源码、前端页面、
  提示词与策略配置、测试、文档；apikey.txt、data、.git、.workbuddy 受保护），门禁做编译、
  JSON 与 roles/html 结构校验及离线回归，通过即以 --no-ff 合并回主干并记入 evolutions；
  回滚用 git revert 生成撤回提交。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from omni import canvas, capabilities, config as cfg, fsops, kernel, providers, store, vcs

EVOLVE_KINDS = kernel.EVOLVE_KINDS
_PATTERN_REVISION_WORDS = ("修订", "更新", "修改", "改为", "改成", "完善", "优化", "调整", "补充")
_KERNEL_MAX_ROUNDS = 18
_KERNEL_RESULT_LIMIT = 6000
_KERNEL_STEP_LIMIT = 20
_HTML_MIN_CHARS = 500


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _evo_id() -> str:
    return "e_" + uuid.uuid4().hex[:10]


def _row(r: Any) -> dict:
    d = dict(r)
    for key in ("spec", "gate"):
        try:
            d[key] = json.loads(d.get(key) or "{}")
        except json.JSONDecodeError:
            d[key] = {}
    return d


def get_evolution(evo_id: str) -> dict | None:
    with cfg_store_db() as conn:
        row = conn.execute("SELECT * FROM evolutions WHERE id=?", (evo_id,)).fetchone()
    return _row(row) if row else None


def cfg_store_db():
    from omni import store as _store

    return _store._db()


def list_evolutions(limit: int = 100, kind: str | None = None) -> list[dict]:
    sql = "SELECT * FROM evolutions"
    args: list[Any] = []
    if kind:
        sql += " WHERE kind=?"
        args.append(kind)
    sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
    args.append(int(limit))
    with cfg_store_db() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [_row(r) for r in rows]


def _save_evolution(rec: dict) -> None:
    with cfg_store_db() as conn:
        conn.execute(
            "INSERT INTO evolutions(id,kind,name,request,spec,body,summary,status,gate,target,tokens,model,created_at,decided_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(id) DO UPDATE SET kind=excluded.kind, name=excluded.name, request=excluded.request,"
            " spec=excluded.spec, body=excluded.body, summary=excluded.summary, status=excluded.status,"
            " gate=excluded.gate, target=excluded.target, tokens=excluded.tokens, model=excluded.model,"
            " decided_at=excluded.decided_at",
            (
                rec["id"],
                rec["kind"],
                rec["name"],
                rec.get("request", ""),
                json.dumps(rec.get("spec") or {}, ensure_ascii=False),
                rec.get("body", ""),
                rec.get("summary", ""),
                rec["status"],
                json.dumps(rec.get("gate") or {}, ensure_ascii=False),
                rec.get("target", ""),
                int(rec.get("tokens") or 0),
                rec.get("model", ""),
                rec.get("created_at") or _now(),
                rec.get("decided_at"),
            ),
        )


def _update_evolution(evo_id: str, **fields: Any) -> None:
    if not fields:
        return
    cols = []
    vals: list[Any] = []
    for k, v in fields.items():
        if k in ("spec", "gate"):
            v = json.dumps(v or {}, ensure_ascii=False)
        cols.append(f"{k}=?")
        vals.append(v)
    vals.append(evo_id)
    with cfg_store_db() as conn:
        conn.execute(f"UPDATE evolutions SET {', '.join(cols)} WHERE id=?", vals)


def _extract_json(text: str) -> dict | None:
    return kernel._extract_json(text)


def _schema_prompt(kind: str) -> str:
    return {
        "skill": (
            '输出格式：{"name":"技能名","description":"一句话说明适用场景","summary":"简短摘要",'
            '"body":"完整技能正文 markdown，含步骤与验收标准"}。只输出 JSON。'
        ),
        "mcp": (
            '输出格式：{"name":"服务名","summary":"一句话摘要","server":{"transport":"stdio","command":"npx",'
            '"args":["-y","pkg"],"env":{}}} 或 {"name":"服务名","summary":"一句话摘要",'
            '"server":{"transport":"http","url":"https://example.com/mcp","headers":{}}}。只输出 JSON。'
        ),
        "component": (
            '输出格式：{"name":"组件名","summary":"一句话摘要","spec":{...}}，type 可为 http / command / prompt。'
            'http 可用字段：url、method、headers、params/query、body、body_type(json|form|raw)、timeout、'
            'inputs（{"参数名":{"description":"说明","required":true,"default":值}}）、'
            'response（{"path":"字段路径","media_path":"媒体字段路径","media_type":"image|audio|video|file","filename":"输出文件名"}）、'
            'poll（异步任务轮询：{"url":"含 {{response.id}}","status_path":"status","done":["succeeded"],"failed":["failed"],"result_path":"result","interval":2,"max_wait":300}）。'
            '模板占位符用 {{参数名}}，密钥用 {{env.环境变量名}} 不要写明文；'
            '搜索/数据类用 response.path 提取结果，图片/音频/视频生成同步返回 URL/base64 时用 response.media_path + media_type，异步任务用 poll 后再取媒体。'
            'command 用 {"type":"command","command":"...","args":[],"env":{},"inputs":{}}，prompt 用 '
            '{"type":"prompt","template":"...","inputs":{}}。只输出 JSON。'
        ),
        "pattern": (
            '输出格式：{"name":"模式名","summary":"一句话摘要","body":"完整正文：角色定位、结构、步骤、约束与输出格式"}。'
            "name 只写模式名本身，不带版本号、文件名或说明；"
            "正文写成可直接执行的行为规范，具体到动作与检查项，不写空泛描述，不超过 6000 字。只输出 JSON。"
        ),
        "template": (
            '输出格式：{"name":"模板名","kind":"full|fragment","description":"一句话说明",'
            '"params_schema":[{"name":"参数名","type":"text|image|video|audio|asset|json|number|bool",'
            '"required":true,"default":"可选默认值","description":"说明"}],'
            '"graph":{"nodes":[{"id":"节点id","title":"标题","capability":"已注册组件名",'
            '"group":"可选组id","params":{"参数":"值或 $param.参数名"}}],'
            '"edges":[{"id":"e1","from":["节点id","输出端口"],"to":["节点id","输入端口"],"slot":0}],'
            '"groups":[{"id":"组id","title":"组标题","params":{}}]},'
            '"ports":{"inputs":[],"outputs":[{"name":"video","type":"video"}]}}。'
            "节点只能引用需求/参考材料中出现的已注册组件；参数占位符写成 $param.<参数名> 并在 params_schema 声明；"
            "有序输入端口用 slot 0..n-1。只输出 JSON。"
        ),
        "contract": (
            '输出格式：{"id":"契约id（字母数字下划线连字符，小写）","name":"契约名","description":"说明",'
            '"rules":[{"id":"规则id","check":"检查名","level":"error|warn|off","params":{}}]}。'
            "check 只能用：port_type、unknown_param、version_drift、capability_whitelist、no_command、"
            "output_type_present、max_nodes。params 示例：output_type_present 用 {\"types\":[\"video\"],\"terminal\":true}；"
            "max_nodes 用 {\"max\":20}；capability_whitelist 用 {\"allow\":[\"能力名\"],\"allow_types\":[\"http\"]}；"
            "其余为空对象。至少一条规则。只输出 JSON。"
        ),
        "port_type": (
            '输出格式：{"name":"类型词（小写字母开头，仅小写字母数字下划线，最长 32 字符）",'
            '"base":"text|image|video|audio|json|any 或已有类型词","description":"该类型承载什么数据"}。只输出 JSON。'
        ),
    }.get(kind, "")


def _gen_messages(kind: str, request: str, name: str, source: str = "") -> list[dict]:
    sys_prompt = (
        "你是 OMNI 的能力生成器。根据需求产出一个可直接登记的 JSON 对象，不要输出任何其他文字。"
        "名称只用中英文、数字、点、下划线、连字符。内容必须具体可执行，不写泛泛描述。"
    )
    user = f"需求：{request}\n"
    if name:
        user += f"指定名称：{name}\n"
    if source:
        snippet = source if len(source) <= 4000 else source[:4000] + f"…（共 {len(source)} 字，已截断）"
        user += f"参考材料：\n{snippet}\n"
    user += _schema_prompt(kind)
    return [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user}]


def _call(
    registry: cfg.Registry, tier: str, complete: Callable, messages: list[dict], max_tokens: int = 6000
) -> providers.ChatResult:
    tier = tier if tier in registry.tiers else next(iter(registry.tiers))
    return complete(
        registry, tier, messages, temperature=0.3, max_tokens=max_tokens, enable_thinking=False
    )


def _choose_tier(registry: cfg.Registry, prefer: str = "mid") -> str:
    return prefer if prefer in registry.tiers else next(iter(registry.tiers))


def _clean_evo_name(raw: Any, fallback: str = "") -> str:
    s = str(raw or "").strip()
    if not s:
        s = fallback
    s = s[:60]
    try:
        return capabilities._clean_name(s)
    except ValueError:
        cleaned = "".join(ch if (ch.isalnum() or ch in "._- ") else "-" for ch in s).strip(" -.")
        return (cleaned or "item")[:60]


# ---------- 配置级：pattern ----------


def _clean_pattern_name(raw: Any) -> str:
    """清洗 pattern 名称：去书名号引号与尾部版本号（如「v1」「第2版」）。"""
    s = str(raw or "").strip().strip("「」『』《》\"\'")
    s = re.sub(r"[\s_\-]*[vV]\d+(\.\d+)?$", "", s).strip()
    s = re.sub(r"[\s（(]*第?\d+版[)）]?$", "", s).strip()
    return s[:60]


def _finish_pattern(rec: dict, obj: dict, request: str, name: str) -> dict:
    evo_id = rec["id"]
    pname = _clean_pattern_name(obj.get("name") or name or "")
    summary = str(obj.get("summary") or obj.get("description") or "").strip()[:200]
    body = str(obj.get("body") or "").strip()
    rec["summary"] = summary
    rec["body"] = body
    errs: list[str] = []
    if not pname:
        errs.append("pattern 名称缺失")
    if len(body) < 20:
        errs.append("pattern 正文为空或过短（至少 20 字）")
    if len(body) > 12000:
        errs.append("pattern 正文超过 12000 字上限")
    if errs:
        rec["name"] = pname or "pattern"
        rec["status"] = "rejected"
        rec["gate"] = {"ok": False, "errors": errs}
        rec["decided_at"] = _now()
        _save_evolution(rec)
        return get_evolution(evo_id)  # type: ignore[return-value]
    existing = store.get_pattern(pname)
    previous = None
    renamed_from = ""
    if existing:
        if any(w in request for w in _PATTERN_REVISION_WORDS):
            previous = {
                "name": existing["name"],
                "summary": existing["summary"],
                "body": existing["body"],
                "version": existing["version"],
            }
        else:
            base = pname
            i = 2
            while store.get_pattern(f"{base}-{i}") and i < 100:
                i += 1
            renamed_from = pname
            pname = f"{base}-{i}"
    p = store.save_pattern(pname, body, summary, source="omni")
    gate: dict[str, Any] = {
        "ok": True,
        "errors": [],
        "checks": ["schema", "pattern"],
        "pattern_id": p["id"],
        "version": p["version"],
    }
    if previous:
        gate["previous"] = previous
    if renamed_from:
        gate["renamed_from"] = renamed_from
    rec["name"] = p["name"]
    rec["summary"] = summary or p["summary"]
    rec["spec"] = {"pattern_id": p["id"], "version": p["version"], "name": p["name"]}
    rec["target"] = p["id"]
    rec["status"] = "applied"
    rec["gate"] = gate
    rec["decided_at"] = _now()
    _save_evolution(rec)
    return get_evolution(evo_id)  # type: ignore[return-value]


def _derive_pattern_meta(source: str, name: str) -> tuple[str, str]:
    """从素材正文派生 pattern 名称与摘要，跳过标题行。"""
    def _clean(line: str) -> str:
        s = line.strip()
        s = re.sub(r"^#{1,6}\s+", "", s)
        s = re.sub(r"^[>\-\*\+]\s+", "", s)
        s = re.sub(r"\*\*|__|`", "", s)
        return s.strip()

    lines = [_clean(l) for l in source.splitlines()]
    lines = [s for s in lines if s]
    pname = _clean_pattern_name(name)
    if not pname:
        for line in source.splitlines():
            m = re.match(r"^#{1,6}\s+(.+)$", line.strip())
            if m:
                raw_name = re.sub(r"^(pattern|模式)\s*[:：]\s*", "", m.group(1), flags=re.I)
                pname = _clean_pattern_name(raw_name)
                break
        pname = pname or "pattern"
    summary = ""
    for s in lines:
        low = s.lower()
        if low == pname.lower() or (pname and s.endswith(pname) and len(s) <= len(pname) + 12):
            continue
        if re.match(r"^(pattern|模式)\s*[:：]", s, re.I):
            continue
        if any(k in s for k in ("一句话", "定位", "摘要", "概述")):
            summary = s
            break
        if not summary and len(s) >= 20:
            summary = s
    return pname[:60], summary[:120]


def _finish_pattern_source(rec: dict, source: str, request: str, name: str) -> dict:
    """素材全文直接作为 pattern 正文登记，不再经模型改写，避免长 JSON 截断。"""
    pname, summary = _derive_pattern_meta(source, name)
    rec["tokens"] = 0
    rec["model"] = ""
    return _finish_pattern(rec, {"name": pname, "summary": summary, "body": source}, request, name)


# ---------- 画布向：模板 / 契约 / 端口类型词 ----------


def _clean_contract_id(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    s = re.sub(r"[^a-z0-9_.-]+", "-", s).strip("-.")
    if not s:
        s = "contract"
    if not re.match(r"^[A-Za-z0-9]", s):
        s = "c-" + s
    return s[:60]


def _finish_template(rec: dict, obj: dict, request: str, name: str, user_id: int) -> dict:
    evo_id = rec["id"]
    raw = obj.get("template") if isinstance(obj.get("template"), dict) else obj
    tname = str(raw.get("name") or name or "未命名模板").strip()[:80]
    payload = {
        "kind": str(raw.get("kind") or "full").strip().lower(),
        "name": tname,
        "description": str(raw.get("description") or "").strip()[:500],
        "params_schema": raw.get("params_schema") or [],
        "ports": raw.get("ports") or {},
        "graph": raw.get("graph") or {},
    }
    try:
        res = canvas.validate_template(payload, owner_id=user_id or None)
    except Exception as e:
        res = {"ok": False, "findings": [{"level": "error", "message": f"{type(e).__name__}: {e}"}]}
    rec["name"] = tname
    rec["summary"] = payload["description"][:200]
    rec["spec"] = {"template": payload}
    if not res.get("ok"):
        errs = [str(f.get("message") or "")[:160] for f in res.get("findings") or [] if f.get("level") == "error"]
        rec["status"] = "rejected"
        rec["gate"] = {"ok": False, "errors": errs or ["模板校验未通过"]}
        rec["decided_at"] = _now()
        _save_evolution(rec)
        return get_evolution(evo_id)  # type: ignore[return-value]
    # 记录保存前的个人模板版本，供回滚
    prev: dict | None = None
    with cfg_store_db() as conn:
        row = conn.execute(
            "SELECT * FROM templates WHERE kind=? AND scope='personal' AND owner_id=? AND name=?",
            (payload["kind"], int(user_id or 0), tname),
        ).fetchone()
    if row:
        prev = {
            "template_id": row["id"],
            "version": int(row["latest_version"]),
            "description": row["description"] or "",
        }
    try:
        saved = canvas.save_template(
            tname,
            payload["kind"],
            scope="personal",
            owner_id=int(user_id or 0),
            description=payload["description"],
            graph=payload["graph"],
            params_schema=payload["params_schema"],
            ports=payload["ports"],
            note=f"evolve {evo_id}: {request[:100]}",
            created_by=int(user_id or 0),
        )
    except canvas.CanvasError as e:
        rec["status"] = "rejected"
        rec["gate"] = {"ok": False, "errors": [str(e)[:400]]}
        rec["decided_at"] = _now()
        _save_evolution(rec)
        return get_evolution(evo_id)  # type: ignore[return-value]
    warns = [str(f.get("message") or "")[:160] for f in res.get("findings") or [] if f.get("level") == "warn"]
    rec["spec"] = {
        "template_id": saved["id"],
        "kind": saved["kind"],
        "version": saved["version"],
        "name": saved["name"],
        "owner_id": int(user_id or 0),
    }
    rec["target"] = saved["id"]
    rec["status"] = "applied"
    rec["gate"] = {
        "ok": True,
        "errors": [],
        "checks": ["schema", "template"],
        "version": saved["version"],
        "capabilities": res.get("capabilities") or [],
        "warnings": warns[:5],
        "previous": prev,
    }
    rec["decided_at"] = _now()
    _save_evolution(rec)
    return get_evolution(evo_id)  # type: ignore[return-value]


def _finish_contract(rec: dict, obj: dict, request: str, name: str, user_id: int) -> dict:
    evo_id = rec["id"]
    raw = obj.get("contract") if isinstance(obj.get("contract"), dict) else obj
    raw = dict(raw)
    raw["id"] = _clean_contract_id(raw.get("id") or name or raw.get("name") or "contract")
    raw.setdefault("name", name or raw["id"])
    rules = raw.get("rules")
    rec["name"] = str(raw.get("name") or raw["id"])[:80]
    errs: list[str] = []
    c: dict | None = None
    if not isinstance(rules, list) or not rules:
        errs.append("契约至少需要一条规则")
    else:
        try:
            c = canvas.normalize_contract(raw)
        except canvas.CanvasError as e:
            errs.append(str(e)[:300])
    if errs or c is None:
        rec["status"] = "rejected"
        rec["gate"] = {"ok": False, "errors": errs or ["契约校验未通过"]}
        rec["decided_at"] = _now()
        _save_evolution(rec)
        return get_evolution(evo_id)  # type: ignore[return-value]
    rec["summary"] = c.get("description") or ""
    rec["spec"] = {"contract": c, "owner_id": int(user_id or 0)}
    rec["status"] = "pending"
    rec["gate"] = {
        "ok": True,
        "errors": [],
        "checks": ["schema", "contract"],
        "rules": len(c["rules"]),
        "pending": "契约进入共享层需人工审批（approve）",
    }
    rec["decided_at"] = None
    _save_evolution(rec)
    return get_evolution(evo_id)  # type: ignore[return-value]


def _finish_port_type(rec: dict, obj: dict, request: str, name: str, user_id: int) -> dict:
    evo_id = rec["id"]
    raw = obj.get("port_type") if isinstance(obj.get("port_type"), dict) else obj
    nm = str(raw.get("name") or name or "").strip().lower()
    base = str(raw.get("base") or raw.get("parent") or "any").strip().lower()
    desc = str(raw.get("description") or "").strip()[:200]
    rec["name"] = nm or "port_type"
    rec["summary"] = desc
    try:
        saved = canvas.save_port_type(nm, base=base, description=desc, owner_id=int(user_id or 0), source="omni")
    except canvas.CanvasError as e:
        rec["status"] = "rejected"
        rec["gate"] = {"ok": False, "errors": [str(e)[:300]]}
        rec["decided_at"] = _now()
        _save_evolution(rec)
        return get_evolution(evo_id)  # type: ignore[return-value]
    rec["spec"] = {"name": saved["name"], "base": saved["base"], "owner_id": int(user_id or 0)}
    rec["target"] = f"port_type:{saved['name']}"
    rec["status"] = "applied"
    rec["gate"] = {"ok": True, "errors": [], "checks": ["schema", "port_type"]}
    rec["decided_at"] = _now()
    _save_evolution(rec)
    return get_evolution(evo_id)  # type: ignore[return-value]


# ---------- 源码级：fork 内自主编辑 + 门禁 + 合并 ----------

_KERNEL_SYSTEM = (
    "你是 OMNI 的自我进化器：在隔离的 fork 副本内按需求修改项目自身，可改源码、前端页面"
    "（omni/static/index.html）、提示词与策略（config/*.json）、测试与文档。\n"
    "每轮只输出一个 JSON 对象：{\"actions\":[...]}，动作按顺序执行，可用工具：\n"
    "- {\"tool\":\"list\",\"path\":\"omni\"} 列目录\n"
    "- {\"tool\":\"read\",\"path\":\"文件\",\"offset\":1,\"limit\":200} 按行读文件，默认前 200 行\n"
    "- {\"tool\":\"grep\",\"pattern\":\"正则\",\"path\":\"omni\",\"glob\":\"*.py\"} 检索\n"
    "- {\"tool\":\"write\",\"path\":\"文件\",\"content\":\"完整正文\"} 新建或覆盖文件\n"
    "- {\"tool\":\"patch\",\"path\":\"文件\",\"edits\":[{\"old\":\"原文\",\"new\":\"替换\"}]} 精确替换，old 须在文件内唯一出现\n"
    "- {\"tool\":\"mkdir\",\"path\":\"目录\"} 建目录；{\"tool\":\"delete\",\"path\":\"路径\"} 删除\n"
    "- {\"tool\":\"run\",\"argv\":[\"python\",\"tests/e2e_runner.py\"],\"cwd\":\"\",\"timeout\":120} 在 fork 根执行命令\n"
    "- {\"tool\":\"done\",\"summary\":\"一句话改动摘要\"} 改动完成\n"
    "规则：先读后改，最小改动，只改与需求相关的文件；apikey.txt、data、.git、.workbuddy 禁止访问；"
    "改动须保持现有回归通过；完成时调用 done。"
    "大文件（超过 500 行）禁止通读：先用 grep 定位关键函数、id、class 或注释，再按 offset/limit（每次 120-200 行）"
    "只读目标区间；已知行号时直接按行号读。首轮可并行发多个 grep/read 动作，定位后立即 patch，"
    "不要让每一轮只做一个 read。改完用 run 做语法校验，再 done。"
)


def _fmt_tool_result(obj: Any) -> str:
    text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    if len(text) > _KERNEL_RESULT_LIMIT:
        text = text[:_KERNEL_RESULT_LIMIT] + f"…（截断，共 {len(text)} 字）"
    return text


def _kernel_tool(fork_dir: str, act: dict) -> Any:
    tool = str(act.get("tool") or "").strip().lower()
    if tool == "list":
        return fsops.list_dir(fork_dir, act.get("path") or "")
    if tool == "read":
        return fsops.read_file(
            fork_dir,
            act.get("path") or "",
            offset=int(act.get("offset") or 1),
            limit=int(act.get("limit") or 200),
        )
    if tool == "grep":
        return fsops.grep(
            fork_dir, act.get("pattern") or "", rel=act.get("path") or "", glob=act.get("glob") or ""
        )
    if tool == "write":
        return fsops.write_file(fork_dir, act.get("path") or "", act.get("content"))
    if tool == "patch":
        return fsops.patch_file(fork_dir, act.get("path") or "", act.get("edits"))
    if tool == "mkdir":
        return fsops.mkdir(fork_dir, act.get("path") or "")
    if tool == "delete":
        return fsops.delete_path(fork_dir, act.get("path") or "")
    if tool == "run":
        return fsops.run_command(
            fork_dir,
            act.get("argv") or act.get("command") or [],
            cwd=act.get("cwd") or "",
            timeout=act.get("timeout") or 60,
        )
    raise fsops.FsError(f"未知工具: {tool}")


def _kernel_agent(
    request: str,
    name: str,
    fork_dir: str,
    registry: cfg.Registry,
    tier: str,
    complete: Callable,
) -> dict[str, Any]:
    """在 fork 内跑工具循环，返回 {summary, steps, tokens, model, error}。"""
    tree = fsops.tree(fork_dir)
    user = f"需求：{request}\n指定名称：{name or '(自动)'}\n\n仓库文件清单（路径 字节数）：\n{tree}"
    msgs: list[dict] = [
        {"role": "system", "content": _KERNEL_SYSTEM},
        {"role": "user", "content": user},
    ]
    tokens = 0
    model = registry.ref(tier)
    steps: list[str] = []
    fails = 0
    for _round in range(1, _KERNEL_MAX_ROUNDS + 1):
        try:
            res = _call(registry, tier, complete, msgs)
        except Exception as e:
            return {"summary": "", "steps": steps, "tokens": tokens, "model": model,
                    "error": f"生成调用失败: {type(e).__name__}: {e}"}
        tokens += res.prompt_tokens + res.completion_tokens
        model = res.model or model
        text = res.text or ""
        obj = _extract_json(text) or {}
        actions = obj.get("actions")
        if actions is None and obj.get("tool"):
            actions = [obj]
        if not isinstance(actions, list) or not actions:
            fails += 1
            msgs.append({"role": "assistant", "content": text[:6000]})
            msgs.append({"role": "user", "content": '输出无法解析，请只输出 {"actions":[...]} 形式的 JSON。'})
            if fails >= 2:
                return {"summary": "", "steps": steps, "tokens": tokens, "model": model,
                        "error": "动作输出无法解析"}
            continue
        fails = 0
        results: list[str] = []
        done_summary: str | None = None
        for act in actions[:8]:
            if not isinstance(act, dict):
                continue
            tool = str(act.get("tool") or "").strip().lower()
            if tool == "done":
                done_summary = str(act.get("summary") or "").strip()[:200]
                break
            try:
                out = _kernel_tool(fork_dir, act)
                ok = not (isinstance(out, dict) and out.get("ok") is False)
                line = f"{tool} {act.get('path') or act.get('cwd') or ''} " + ("成功" if ok else "失败")
                if isinstance(out, dict) and tool == "run":
                    line += f"（退出码 {out.get('exit_code')}）"
                steps.append(line[:160])
                results.append(f"{line}: {_fmt_tool_result(out)}")
            except Exception as e:
                steps.append(f"{tool} {act.get('path') or ''} 失败: {str(e)[:80]}")
                results.append(f"{tool} 失败: {e}")
        msgs.append({"role": "assistant", "content": text[:6000]})
        if done_summary is not None:
            return {"summary": done_summary, "steps": steps, "tokens": tokens, "model": model, "error": ""}
        msgs.append({"role": "user", "content": "执行结果：\n" + "\n".join(results) + "\n继续下一步，完成后调用 done。"})
        if len(msgs) > 24:
            msgs = msgs[:2] + msgs[-20:]
    return {"summary": "", "steps": steps, "tokens": tokens, "model": model,
            "error": f"超过 {_KERNEL_MAX_ROUNDS} 轮仍未完成"}


def _check_roles(path: Path) -> list[str]:
    errs: list[str] = []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return [f"config/roles.json 读取或解析失败: {e}"]
    roles = raw.get("roles") if isinstance(raw, dict) else None
    if not isinstance(roles, dict):
        return ["config/roles.json 缺少 roles 对象"]
    for key in ("oct", "subagent", "compressor"):
        r = roles.get(key)
        if not isinstance(r, dict):
            errs.append(f"roles.{key} 缺失或非对象")
            continue
        if not isinstance(r.get("tier"), str) or not r.get("tier"):
            errs.append(f"roles.{key}.tier 须为非空字符串")
        if not isinstance(r.get("system"), str) or len(r.get("system") or "") < 10:
            errs.append(f"roles.{key}.system 须为非空提示词")
        if "enable_thinking" in r and not isinstance(r.get("enable_thinking"), bool):
            errs.append(f"roles.{key}.enable_thinking 须为布尔")
    return errs


def _check_html(path: Path, rel: str) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        return [f"{rel} 读取失败: {e}"]
    low = text.lower()
    errs: list[str] = []
    if len(text) < _HTML_MIN_CHARS:
        errs.append(f"{rel} 内容过短（{len(text)} 字）")
    if "<html" not in low or "</html>" not in low:
        errs.append(f"{rel} 缺少 <html> 结构标签")
    return errs


def _run_regression_default(fork_dir: str, timeout: int = 240) -> tuple[bool, str]:
    if not (Path(fork_dir) / "tests" / "e2e_runner.py").exists():
        return False, "缺少 tests/e2e_runner.py"
    try:
        proc = subprocess.run(
            [sys.executable, "tests/e2e_runner.py"],
            cwd=str(fork_dir),
            capture_output=True,
            timeout=timeout,
            env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        )
    except subprocess.TimeoutExpired:
        return False, "离线回归超时"
    out = (proc.stdout or b"").decode("utf-8", "replace") + (proc.stderr or b"").decode("utf-8", "replace")
    return proc.returncode == 0, out[-1500:]


def _gate_fork(fork_dir: str, runner: Callable[[str], tuple[bool, str]] | None = None) -> dict[str, Any]:
    gate: dict[str, Any] = {
        "ok": False, "errors": [], "compile": False, "regression": "skipped", "changed": [], "output": "",
    }
    try:
        changes = vcs.staged_changes(fork_dir)
    except vcs.VcsError as e:
        gate["errors"].append(f"读取改动失败: {e}")
        return gate
    if not changes:
        gate["errors"].append("未产生任何文件改动")
        return gate
    gate["changed"] = [c["path"] for c in changes]
    deny = {d.lower() for d in fsops.DENY_NAMES}
    for ch in changes:
        if ch["path"].split("/", 1)[0].lower() in deny:
            gate["errors"].append(f"改动包含受保护路径: {ch['path']}")
    if gate["errors"]:
        return gate
    rootp = Path(fork_dir)
    for ch in changes:
        if ch["code"] == "D":
            continue
        p = rootp / ch["path"]
        suffix = p.suffix.lower()
        if suffix == ".py":
            try:
                compile(p.read_text(encoding="utf-8"), ch["path"], "exec")
            except SyntaxError as e:
                gate["errors"].append(f"语法错误 {ch['path']}: {e}")
            except (OSError, UnicodeDecodeError) as e:
                gate["errors"].append(f"读取失败 {ch['path']}: {e}")
        elif suffix == ".json":
            try:
                json.loads(p.read_text(encoding="utf-8"))
            except (ValueError, OSError, UnicodeDecodeError) as e:
                gate["errors"].append(f"JSON 格式错误 {ch['path']}: {e}")
        elif suffix == ".html":
            gate["errors"].extend(_check_html(p, ch["path"]))
    if any(c["path"] == "config/roles.json" and c["code"] != "D" for c in changes):
        gate["errors"].extend(_check_roles(rootp / "config" / "roles.json"))
    if gate["errors"]:
        return gate
    gate["compile"] = True
    fn = runner or _run_regression_default
    try:
        ok, out = fn(fork_dir)
    except Exception as e:
        ok, out = False, f"{type(e).__name__}: {e}"
    gate["regression"] = "pass" if ok else "fail"
    gate["output"] = (out or "")[-1500:]
    if not ok:
        gate["errors"].append("离线回归未通过")
        return gate
    gate["ok"] = True
    return gate


def _fork_record_active() -> dict | None:
    """单写者：同一时刻仅允许一个 fork 候选；副本已丢失的陈旧记录自动作废。"""
    for r in list_evolutions(200, kind="kernel"):
        if r["status"] != "forked":
            continue
        d = Path((r.get("spec") or {}).get("fork_dir") or "")
        if d.exists():
            return r
        gate = dict(r.get("gate") or {})
        gate["ok"] = False
        gate["errors"] = list(gate.get("errors") or []) + ["fork 副本已丢失，候选作废"]
        _update_evolution(r["id"], status="rejected", decided_at=_now(), gate=gate)
    return None


def _propose_kernel(
    rec: dict,
    request: str,
    name: str,
    registry: cfg.Registry,
    tier: str,
    complete: Callable,
    gate_runner: Callable[[str], tuple[bool, str]] | None,
) -> dict:
    evo_id = rec["id"]

    def reject(errors: list[str], gate: dict | None = None) -> dict:
        g = dict(gate or {})
        g["ok"] = False
        g["errors"] = list(g.get("errors") or []) + list(errors or [])
        rec["gate"] = g
        rec["status"] = "rejected"
        rec["decided_at"] = _now()
        _save_evolution(rec)
        return get_evolution(evo_id)  # type: ignore[return-value]

    root = cfg.ROOT
    try:
        vcs.ensure_repo(root)
    except vcs.VcsError as e:
        return reject([f"git 基线失败: {e}"])
    active = _fork_record_active()
    if active:
        return reject([f"已有进行中的自改候选 {active['id']}，须先合并或回滚"])
    try:
        fork = vcs.worktree_add(root, evo_id)
    except vcs.VcsError as e:
        return reject([f"fork 失败: {e}"])
    rec["spec"] = {"branch": fork["branch"], "fork_dir": fork["dir"], "base": fork["base"]}
    rec["status"] = "forked"
    _save_evolution(rec)
    merged = False
    try:
        res = _kernel_agent(request, name, fork["dir"], registry, tier, complete)
        rec["tokens"] = res["tokens"]
        rec["model"] = res["model"]
        rec["summary"] = (res.get("summary") or "")[:200]
        rec["name"] = _clean_evo_name(name or rec["summary"][:24] or "self-edit", "kernel")
        if res.get("error"):
            return reject([res["error"]], {"steps": res["steps"][-_KERNEL_STEP_LIMIT:]})
        gate = _gate_fork(fork["dir"], runner=gate_runner)
        gate["steps"] = res["steps"][-_KERNEL_STEP_LIMIT:]
        if not gate.get("ok"):
            rec["gate"] = gate
            rec["status"] = "rejected"
            rec["decided_at"] = _now()
            _save_evolution(rec)
            return get_evolution(evo_id)  # type: ignore[return-value]
        msg = f"omni evolve {evo_id}: {rec['summary'] or request[:60]}"
        try:
            commit_sha = vcs.commit_dir(fork["dir"], msg)
            merge_sha = vcs.merge(root, fork["branch"], msg)
        except vcs.VcsError as e:
            return reject([str(e)], gate)
        merged = True
        vcs.remove_worktree(root, fork["dir"], fork["branch"])
        gate["commit"] = commit_sha
        gate["merge_commit"] = merge_sha
        rec["gate"] = gate
        rec["target"] = ",".join(gate.get("changed") or [])[:300]
        rec["status"] = "applied"
        rec["decided_at"] = _now()
        _save_evolution(rec)
        return get_evolution(evo_id)  # type: ignore[return-value]
    except Exception as e:
        return reject([f"生成失败: {type(e).__name__}: {e}"])
    finally:
        if not merged:
            vcs.remove_worktree(root, fork["dir"], fork["branch"])


# ---------- 候选入口 ----------


def propose(
    kind: str,
    request: str,
    *,
    name: str = "",
    source_text: str = "",
    registry: cfg.Registry | None = None,
    complete: Callable = providers.chat,
    tier: str = "mid",
    gate_runner: Callable[[str], tuple[bool, str]] | None = None,
    user_id: int | None = None,
) -> dict:
    """生成候选并过门禁。返回 evolutions 行（spec/gate 已解析）。

    source_text 非空且 kind=pattern 时，直接以该素材全文作为正文登记。
    """
    kind = (kind or "").strip().lower()
    if kind not in EVOLVE_KINDS:
        raise cfg.ConfigError(f"未知进化类型 {kind}，可选: {', '.join(EVOLVE_KINDS)}")
    request = (request or "").strip()
    if not request:
        raise cfg.ConfigError("进化需求为空")
    registry = registry or cfg.load_registry(user_id=user_id)
    tier = _choose_tier(registry, tier)
    evo_id = _evo_id()
    rec: dict[str, Any] = {
        "id": evo_id,
        "kind": kind,
        "name": name or kind,
        "request": request,
        "spec": {},
        "body": "",
        "summary": "",
        "status": "rejected",
        "gate": {"ok": False, "errors": []},
        "target": "",
        "tokens": 0,
        "model": "",
        "created_at": _now(),
        "decided_at": None,
    }
    if kind == "kernel":
        return _propose_kernel(rec, request, name, registry, tier, complete, gate_runner)
    source = (source_text or "").strip()
    if kind == "pattern" and len(source) >= 20:
        return _finish_pattern_source(rec, source, request, name)
    try:
        msgs = _gen_messages(kind, request, name, source if kind in ("template", "contract", "port_type") else "")
        res = _call(registry, tier, complete, msgs, max_tokens=8000 if kind == "pattern" else 6000)
        rec["tokens"] = res.prompt_tokens + res.completion_tokens
        rec["model"] = res.model
        obj = _extract_json(res.text)
        if obj is None:
            rec["status"] = "rejected"
            finish = getattr(res, "finish_reason", "") or "未知"
            err = (
                f"输出被长度上限截断（finish_reason=length，输出 {len(res.text or '')} 字），"
                "改用子 agent 产出正文素材后以 asset_id 引用"
                if finish == "length"
                else f"输出无法解析为 JSON（finish_reason={finish}，输出 {len(res.text or '')} 字）"
            )
            rec["gate"] = {"ok": False, "errors": [err]}
            rec["decided_at"] = _now()
            _save_evolution(rec)
            return get_evolution(evo_id)  # type: ignore[return-value]
        if kind == "pattern":
            return _finish_pattern(rec, obj, request, name)
        if kind == "template":
            return _finish_template(rec, obj, request, name, int(user_id or 0))
        if kind == "contract":
            return _finish_contract(rec, obj, request, name, int(user_id or 0))
        if kind == "port_type":
            return _finish_port_type(rec, obj, request, name, int(user_id or 0))

        cap_name = _clean_evo_name(obj.get("name") or name, kind)
        summary = str(obj.get("summary") or obj.get("description") or "").strip()[:200]
        if kind == "skill":
            spec = {"description": str(obj.get("description") or summary or "").strip()[:200]}
            for k in ("license", "allowed_tools", "version", "metadata"):
                if obj.get(k) not in (None, "", [], {}):
                    spec[k] = obj[k]
            body = str(obj.get("body") or "").strip()
        elif kind == "mcp":
            spec = obj.get("server") if isinstance(obj.get("server"), dict) else {
                k: v for k, v in obj.items() if k not in ("kind", "name", "summary", "body", "description", "reason")
            }
            body = ""
        else:
            spec = obj.get("spec") if isinstance(obj.get("spec"), dict) else {
                k: v for k, v in obj.items() if k not in ("kind", "name", "summary", "body", "reason")
            }
            body = str(obj.get("body") or "").strip()
        errs = capabilities.validate_capability(kind, cap_name, spec or {}, body)
        rec["name"] = cap_name
        rec["summary"] = summary
        rec["body"] = body
        if errs:
            rec["status"] = "rejected"
            rec["gate"] = {"ok": False, "errors": errs}
            rec["spec"] = spec if isinstance(spec, dict) else {}
            rec["decided_at"] = _now()
            _save_evolution(rec)
            return get_evolution(evo_id)  # type: ignore[return-value]
        norm, body2 = capabilities.normalize_spec(kind, spec, body)
        saved = capabilities.save_capability(
            kind, cap_name, summary=summary, spec=norm, body=body2, source="omni", status="active"
        )
        rec["spec"] = norm
        rec["body"] = body2
        rec["target"] = saved["id"]
        rec["status"] = "promoted"
        rec["gate"] = {"ok": True, "errors": [], "checks": ["schema", "registry"], "version": saved["version"]}
        rec["decided_at"] = _now()
        _save_evolution(rec)
        return get_evolution(evo_id)  # type: ignore[return-value]
    except cfg.ConfigError:
        raise
    except Exception as e:
        rec["status"] = "rejected"
        rec["gate"] = {"ok": False, "errors": [f"生成失败: {type(e).__name__}: {e}"]}
        rec["decided_at"] = _now()
        _save_evolution(rec)
        return get_evolution(evo_id)  # type: ignore[return-value]


def approve(evo_id: str) -> dict:
    """批准候选：共享层契约候选在门禁通过后写入契约库；内核候选仍自动合并（保留兼容接口）。"""
    rec = get_evolution(evo_id)
    if not rec:
        raise cfg.ConfigError(f"候选不存在: {evo_id}")
    if rec["kind"] == "contract":
        if rec["status"] != "pending":
            raise cfg.ConfigError(f"候选状态为 {rec['status']}，不可批准")
        payload = (rec.get("spec") or {}).get("contract")
        if not isinstance(payload, dict):
            raise cfg.ConfigError("候选缺少契约内容")
        try:
            saved = canvas.save_contract(payload, scope="team", created_by=int((rec.get("spec") or {}).get("owner_id") or 0))
        except canvas.CanvasError as e:
            raise cfg.ConfigError(f"契约应用失败: {e}")
        gate = dict(rec.get("gate") or {})
        gate["ok"] = True
        gate["applied_version"] = saved["version"]
        gate["target"] = f"{saved['id']}@v{saved['version']}"
        spec = dict(rec.get("spec") or {})
        spec["contract"] = saved
        spec["version"] = saved["version"]
        _update_evolution(
            evo_id, status="applied", decided_at=_now(), gate=gate, spec=spec,
            target=f"{saved['id']}@v{saved['version']}",
        )
        return get_evolution(evo_id)  # type: ignore[return-value]
    if rec["kind"] != "kernel":
        raise cfg.ConfigError("仅契约候选支持审批（其余配置级候选校验通过即生效）")
    if rec["status"] == "applied":
        raise cfg.ConfigError("候选已合并生效，无需批准")
    raise cfg.ConfigError(f"候选状态为 {rec['status']}，不可批准")


def reject(evo_id: str, reason: str = "") -> dict:
    rec = get_evolution(evo_id)
    if not rec:
        raise cfg.ConfigError(f"候选不存在: {evo_id}")
    gate = dict(rec.get("gate") or {})
    if reason:
        gate["reject_reason"] = reason[:200]
    if rec["status"] == "forked":
        spec = rec.get("spec") or {}
        if spec.get("fork_dir"):
            vcs.remove_worktree(cfg.ROOT, spec["fork_dir"], spec.get("branch") or "")
        gate["approved"] = False
        _update_evolution(evo_id, status="rejected", decided_at=_now(), gate=gate)
        return get_evolution(evo_id)  # type: ignore[return-value]
    if rec["status"] not in ("pending", "rejected"):
        raise cfg.ConfigError(f"候选状态为 {rec['status']}，不可拒绝")
    gate["approved"] = False
    _update_evolution(evo_id, status="rejected", decided_at=_now(), gate=gate)
    return get_evolution(evo_id)  # type: ignore[return-value]


def rollback(evo_id: str) -> dict:
    """撤回已生效候选：kernel 用 git revert，pattern 恢复上一版正文或删除。"""
    rec = get_evolution(evo_id)
    if not rec:
        raise cfg.ConfigError(f"候选不存在: {evo_id}")
    if rec["status"] != "applied":
        raise cfg.ConfigError(f"候选状态为 {rec['status']}，不可回滚")
    gate = dict(rec.get("gate") or {})
    if rec["kind"] == "kernel":
        merge_sha = gate.get("merge_commit") or ""
        if not merge_sha:
            raise cfg.ConfigError("缺少合并提交记录，无法回滚")
        try:
            revert_sha = vcs.revert(cfg.ROOT, merge_sha)
        except vcs.VcsError as e:
            raise cfg.ConfigError(f"回滚失败: {e}")
        gate["rolled_back"] = True
        gate["revert_commit"] = revert_sha
        _update_evolution(evo_id, status="rolled_back", decided_at=_now(), gate=gate)
        return get_evolution(evo_id)  # type: ignore[return-value]
    if rec["kind"] == "pattern":
        spec = rec.get("spec") or {}
        prev = gate.get("previous")
        if prev:
            store.save_pattern(prev["name"], prev["body"], summary=prev.get("summary") or "", source="omni")
        else:
            store.delete_pattern(spec.get("pattern_id") or "")
        gate["rolled_back"] = True
        _update_evolution(evo_id, status="rolled_back", decided_at=_now(), gate=gate)
        return get_evolution(evo_id)  # type: ignore[return-value]
    if rec["kind"] == "template":
        spec = rec.get("spec") or {}
        tid = str(spec.get("template_id") or "")
        if not tid:
            raise cfg.ConfigError("候选缺少模板 id")
        with cfg_store_db() as conn:
            row = conn.execute("SELECT latest_version FROM templates WHERE id=?", (tid,)).fetchone()
        if row is not None and int(row["latest_version"]) != int(spec.get("version") or 0):
            raise cfg.ConfigError("模板已有更新版本，无法直接回滚该候选")
        prev = gate.get("previous") or {}
        canvas.restore_template_version(tid, int(prev["version"]) if prev.get("version") else None, prev.get("description"))
        gate["rolled_back"] = True
        _update_evolution(evo_id, status="rolled_back", decided_at=_now(), gate=gate)
        return get_evolution(evo_id)  # type: ignore[return-value]
    if rec["kind"] == "contract":
        spec = rec.get("spec") or {}
        c = spec.get("contract") or {}
        cid = str(c.get("id") or "")
        ver = spec.get("version") or gate.get("applied_version")
        if not cid or ver is None:
            raise cfg.ConfigError("候选缺少已应用的契约版本")
        if not canvas.delete_contract_version(cid, int(ver)):
            raise cfg.ConfigError("契约已有更新版本，无法直接回滚该候选")
        gate["rolled_back"] = True
        _update_evolution(evo_id, status="rolled_back", decided_at=_now(), gate=gate)
        return get_evolution(evo_id)  # type: ignore[return-value]
    if rec["kind"] == "port_type":
        spec = rec.get("spec") or {}
        nm = str(spec.get("name") or "")
        owner = int(spec.get("owner_id") or 0)
        if not nm or not canvas.delete_port_type(nm, owner):
            raise cfg.ConfigError("端口类型词不存在或已删除")
        gate["rolled_back"] = True
        _update_evolution(evo_id, status="rolled_back", decided_at=_now(), gate=gate)
        return get_evolution(evo_id)  # type: ignore[return-value]
    raise cfg.ConfigError("仅已生效的候选支持回滚")
