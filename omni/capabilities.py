"""能力注册表：技能（SKILL.md）、MCP 服务、组件（REST / 命令 / 提示模板）与导入导出。

统一存储于 capabilities 表；pattern 的导出导入复用 store.patterns。
导出格式：总包 JSON（omni_bundle）、单技能 SKILL.md、MCP 标准 mcpServers JSON。
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

from omni import store

CAP_KINDS = ("skill", "mcp", "component")
KIND_LABEL = {"skill": "技能", "mcp": "MCP", "component": "组件"}
_NAME_RE = re.compile(r"^[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9._\-\u4e00-\u9fff ]{0,59}$")
_HTTP_URL_RE = re.compile(r"^https?://[^\s]+$", re.I)
_TRANSPORT_ALIAS = {
    "streamable-http": "http",
    "streamablehttp": "http",
    "http": "http",
    "sse": "sse",
    "stdio": "stdio",
}
_COMPONENT_TYPES = ("http", "command", "prompt")
_INPUT_NAME_RE = re.compile(r"^[A-Za-z_\u4e00-\u9fff][A-Za-z0-9_\-\u4e00-\u9fff]{0,39}$")
_PORT_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_PORT_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_PORT_BIND_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _new_id(prefix: str) -> str:
    import uuid

    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _clean_name(name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise ValueError("名称不能为空")
    if not _NAME_RE.match(name):
        raise ValueError("名称非法：仅允许中英文、数字、点、下划线、连字符与空格，长度不超过 60")
    return name


def _str_list(v: Any, field: str) -> list[str]:
    if v in (None, ""):
        return []
    if isinstance(v, str):
        return [v]
    if isinstance(v, list) and all(isinstance(x, (str, int, float)) for x in v):
        return [str(x) for x in v]
    raise ValueError(f"{field} 须为字符串列表")


def _str_dict(v: Any, field: str) -> dict[str, str]:
    if v in (None, ""):
        return {}
    if not isinstance(v, dict):
        raise ValueError(f"{field} 须为对象")
    return {str(k): str(val) for k, val in v.items()}


def normalize_mcp(spec: dict) -> dict:
    """把 mcpServers 条目规范为 {transport, ...}；兼容 command 形式与 url 形式。"""
    if not isinstance(spec, dict):
        raise ValueError("MCP 配置须为对象")
    s = dict(spec)
    if isinstance(s.get("server"), dict):
        s = {**s, **s.pop("server")}
    t = str(s.get("transport") or s.get("type") or "").strip().lower()
    if not t:
        t = "stdio" if (s.get("command") or s.get("args")) else ("http" if s.get("url") else "")
    t = _TRANSPORT_ALIAS.get(t, t)
    if t == "stdio":
        command = str(s.get("command") or "").strip()
        if not command:
            raise ValueError("MCP stdio 配置缺少 command")
        args = s.get("args") or []
        if isinstance(args, str):
            args = [args]
        if not isinstance(args, list) or not all(isinstance(a, (str, int, float)) for a in args):
            raise ValueError("MCP args 须为字符串列表")
        out: dict[str, Any] = {
            "transport": "stdio",
            "command": command,
            "args": [str(a) for a in args],
            "env": _str_dict(s.get("env"), "MCP env"),
        }
        if s.get("cwd"):
            out["cwd"] = str(s["cwd"])
        return out
    if t in ("http", "sse"):
        url = str(s.get("url") or "").strip()
        if not _HTTP_URL_RE.match(url):
            raise ValueError("MCP 远程配置缺少合法 http(s) url")
        out = {
            "transport": t,
            "url": url,
            "headers": _str_dict(s.get("headers"), "MCP headers"),
        }
        return out
    raise ValueError(f"MCP transport 不支持: {t or '(空)'}")


def _normalize_ports(raw: Any) -> dict | None:
    """端口声明：{inputs:[{name,type,required?,ordered?,list?,bind?,description?}], outputs:[{name,type,description?}]}。

    类型词是开放集合（text/image/video/audio/json/any/自定义小写词），这里只校验形态。
    """
    if raw in (None, ""):
        return None
    if not isinstance(raw, dict):
        raise ValueError("ports 须为对象")
    out: dict[str, list[dict]] = {}
    for side in ("inputs", "outputs"):
        items = raw.get(side) or []
        if not isinstance(items, list):
            raise ValueError(f"ports.{side} 须为列表")
        norm: list[dict] = []
        seen: set[str] = set()
        for it in items:
            if not isinstance(it, dict):
                raise ValueError(f"ports.{side} 的端口须为对象")
            name = str(it.get("name") or "").strip()
            if not _PORT_NAME_RE.match(name):
                raise ValueError(f"ports.{side} 端口名非法: {name!r}")
            if name in seen:
                raise ValueError(f"ports.{side} 端口重名: {name}")
            seen.add(name)
            typ = str(it.get("type") or "any").strip().lower()
            if not _PORT_TYPE_RE.match(typ):
                raise ValueError(f"端口 {name} 的 type 非法: {typ!r}")
            d: dict[str, Any] = {"name": name, "type": typ}
            if it.get("description"):
                d["description"] = str(it["description"])[:200]
            if side == "inputs":
                for k in ("required", "ordered", "list"):
                    if it.get(k):
                        d[k] = True
                if it.get("bind"):
                    bind = str(it["bind"]).strip()
                    if not _PORT_BIND_RE.match(bind):
                        raise ValueError(f"端口 {name} 的 bind 非法: {bind!r}")
                    d["bind"] = bind
            norm.append(d)
        out[side] = norm
    if not out["inputs"] and not out["outputs"]:
        return None
    return {"inputs": out["inputs"], "outputs": out["outputs"]}


def normalize_component(spec: dict, body: str = "") -> dict:
    if not isinstance(spec, dict):
        raise ValueError("组件配置须为对象")
    s = dict(spec)
    ctype = str(s.get("type") or "").strip().lower()
    if ctype not in _COMPONENT_TYPES:
        raise ValueError(f"组件 type 须为 {' / '.join(_COMPONENT_TYPES)}")
    inputs = _normalize_inputs(s.get("inputs"))
    ports = _normalize_ports(s.get("ports"))
    max_calls = None
    if s.get("max_calls_per_task") is not None:
        max_calls = _number(s["max_calls_per_task"], "max_calls_per_task", 1, 100000)
        if not isinstance(max_calls, int):
            raise ValueError("max_calls_per_task 须为整数")
    if ctype == "http":
        url = str(s.get("url") or "").strip()
        if not url:
            raise ValueError("http 组件缺少 url")
        if not ("{{" in url or _HTTP_URL_RE.match(url)):
            raise ValueError("http 组件缺少合法 url")
        method = str(s.get("method") or "GET").strip().upper()
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
            raise ValueError(f"http 组件 method 非法: {method}")
        out: dict[str, Any] = {"type": "http", "url": url, "method": method}
        out["headers"] = _str_dict(s.get("headers"), "headers")
        params = s.get("params")
        query = s.get("query")
        if query not in (None, "", {}):
            if params in (None, "", {}):
                params = query
            elif isinstance(params, dict) and isinstance(query, dict):
                params = {**params, **query}
        out["params"] = _str_dict(params, "params")
        if inputs:
            out["inputs"] = inputs
        if ports:
            out["ports"] = ports
        if s.get("body") is not None:
            body_val = s.get("body")
            try:
                json.dumps(body_val, ensure_ascii=False)
            except (TypeError, ValueError):
                raise ValueError("http 组件 body 须可序列化为 JSON")
            out["body"] = body_val
        if s.get("body_type"):
            bt = str(s["body_type"]).strip().lower()
            if bt not in ("json", "form", "raw"):
                raise ValueError("body_type 须为 json / form / raw")
            out["body_type"] = bt
        if s.get("timeout") is not None:
            out["timeout"] = _number(s["timeout"], "timeout", 0.1, 600.0)
        if s.get("response") is not None:
            out["response"] = _normalize_response(s.get("response"))
        if s.get("poll") is not None:
            out["poll"] = _normalize_poll(s.get("poll"))
        if s.get("description"):
            out["description"] = str(s["description"])
        if max_calls is not None:
            out["max_calls_per_task"] = max_calls
        return out
    if ctype == "command":
        command = str(s.get("command") or "").strip()
        if not command:
            raise ValueError("command 组件缺少 command")
        args = s.get("args") or []
        if isinstance(args, str):
            args = [args]
        if not isinstance(args, list) or not all(isinstance(a, (str, int, float)) for a in args):
            raise ValueError("command 组件 args 须为字符串列表")
        out = {
            "type": "command",
            "command": command,
            "args": [str(a) for a in args],
            "env": _str_dict(s.get("env"), "env"),
        }
        if inputs:
            out["inputs"] = inputs
        if ports:
            out["ports"] = ports
        if s.get("cwd"):
            out["cwd"] = str(s["cwd"])
        if s.get("timeout") is not None:
            out["timeout"] = _number(s["timeout"], "timeout", 0.1, 600.0)
        if s.get("description"):
            out["description"] = str(s["description"])
        if max_calls is not None:
            out["max_calls_per_task"] = max_calls
        if s.get("output_file"):
            out["output_file"] = str(s["output_file"]).strip()
        if s.get("output_media_type"):
            omt = str(s["output_media_type"]).strip().lower()
            if omt not in ("image", "audio", "video", "file"):
                raise ValueError("output_media_type 须为 image / audio / video / file")
            out["output_media_type"] = omt
        if s.get("output_filename"):
            out["output_filename"] = str(s["output_filename"]).strip()
        return out
    template = str(s.get("template") or body or "").strip()
    if not template:
        raise ValueError("prompt 组件缺少 template 或正文")
    out = {"type": "prompt", "template": template}
    if inputs:
        out["inputs"] = inputs
    if ports:
        out["ports"] = ports
    if s.get("description"):
        out["description"] = str(s["description"])
    if max_calls is not None:
        out["max_calls_per_task"] = max_calls
    return out


def _number(v: Any, field: str, lo: float, hi: float) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"{field} 须为数字")
    n = float(v)
    if not (lo <= n <= hi):
        raise ValueError(f"{field} 须在 [{lo}, {hi}]")
    return int(n) if n == int(n) else n


def _normalize_inputs(raw: Any) -> dict[str, dict]:
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict):
        raise ValueError("inputs 须为对象")
    out: dict[str, dict] = {}
    for key, val in raw.items():
        name = str(key).strip()
        if not _INPUT_NAME_RE.match(name) or name.startswith(("env.", "response.")):
            raise ValueError(f"inputs 参数名非法: {name}")
        if isinstance(val, str):
            d: dict[str, Any] = {"description": val[:200]}
        elif isinstance(val, dict):
            d = {}
            if val.get("description"):
                d["description"] = str(val["description"])[:200]
            if val.get("required"):
                d["required"] = True
            if "default" in val:
                try:
                    json.dumps(val["default"], ensure_ascii=False)
                except (TypeError, ValueError):
                    raise ValueError(f"inputs.{name}.default 须可序列化为 JSON")
                d["default"] = val["default"]
            if val.get("enum") is not None:
                enum = val["enum"]
                if not isinstance(enum, list) or not enum:
                    raise ValueError(f"inputs.{name}.enum 须为非空列表")
                d["enum"] = enum
            if val.get("type") is not None:
                it = str(val["type"]).strip().lower()
                if it != "asset":
                    raise ValueError(f"inputs.{name}.type 仅支持 asset")
                d["type"] = "asset"
            if val.get("as") is not None:
                am = str(val["as"]).strip().lower()
                if am not in ("data_uri", "path", "url"):
                    raise ValueError(f"inputs.{name}.as 须为 data_uri / path / url")
                if d.get("type") != "asset":
                    raise ValueError(f"inputs.{name}.as 仅可用于 type=asset 的输入")
                d["as"] = am
        else:
            raise ValueError(f"inputs.{name} 须为字符串或对象")
        out[name] = d
    return out


def _normalize_response(raw: Any) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("response 须为对象")
    out: dict[str, Any] = {}
    for key in ("path", "media_path", "filename"):
        if raw.get(key):
            out[key] = str(raw[key]).strip()[:200]
    mt = str(raw.get("media_type") or "").strip().lower()
    if mt:
        if mt not in ("image", "audio", "video", "file"):
            raise ValueError("response.media_type 须为 image / audio / video / file")
        out["media_type"] = mt
    if raw.get("headers") is not None:
        out["headers"] = _str_dict(raw.get("headers"), "response.headers")
    if raw.get("encoding"):
        enc = str(raw["encoding"]).strip().lower()
        if enc not in ("auto", "url", "base64", "binary"):
            raise ValueError("response.encoding 须为 auto / url / base64 / binary")
        out["encoding"] = enc
    return out


def _normalize_poll(raw: Any) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("poll 须为对象")
    url = str(raw.get("url") or "").strip()
    if not url:
        raise ValueError("poll 缺少 url")
    method = str(raw.get("method") or "GET").strip().upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        raise ValueError(f"poll.method 非法: {method}")
    status_path = str(raw.get("status_path") or "").strip()
    if not status_path:
        raise ValueError("poll 缺少 status_path")
    out: dict[str, Any] = {
        "url": url,
        "method": method,
        "status_path": status_path,
        "interval": _number(raw.get("interval", 2), "poll.interval", 0.01, 60.0),
        "max_wait": _number(raw.get("max_wait", 300), "poll.max_wait", 0.1, 1800.0),
    }
    if raw.get("headers") is not None:
        out["headers"] = _str_dict(raw.get("headers"), "poll.headers")
    if raw.get("params") is not None:
        out["params"] = _str_dict(raw.get("params"), "poll.params")
    if raw.get("body") is not None:
        body_val = raw.get("body")
        try:
            json.dumps(body_val, ensure_ascii=False)
        except (TypeError, ValueError):
            raise ValueError("poll.body 须可序列化为 JSON")
        out["body"] = body_val
    if raw.get("body_type"):
        bt = str(raw["body_type"]).strip().lower()
        if bt not in ("json", "form", "raw"):
            raise ValueError("poll.body_type 须为 json / form / raw")
        out["body_type"] = bt
    for key in ("done", "failed"):
        if raw.get(key) is not None:
            vals = _str_list(raw.get(key), f"poll.{key}")
            if not vals:
                raise ValueError(f"poll.{key} 不能为空")
            out[key] = vals
    if raw.get("result_path"):
        out["result_path"] = str(raw["result_path"]).strip()[:200]
    return out

def normalize_spec(kind: str, spec: dict, body: str = "") -> tuple[dict, str]:
    """校验并规范化 spec；返回 (spec, body)。"""
    kind = (kind or "").strip().lower()
    if kind not in CAP_KINDS:
        raise ValueError(f"未知能力类型: {kind}，可选: {', '.join(CAP_KINDS)}")
    spec = dict(spec or {})
    if kind == "skill":
        out = dict(spec)
        allowed = _str_list(out.pop("allowed_tools", out.pop("allowed-tools", [])), "allowed_tools")
        meta = out.get("metadata")
        if meta is not None and not isinstance(meta, dict):
            raise ValueError("skill metadata 须为对象")
        clean: dict[str, Any] = {}
        if out.get("description"):
            clean["description"] = str(out["description"])
        if out.get("license"):
            clean["license"] = str(out["license"])
        if allowed:
            clean["allowed_tools"] = allowed
        if out.get("version") is not None:
            clean["version"] = str(out["version"])
        if isinstance(meta, dict) and meta:
            clean["metadata"] = {str(k): str(v) for k, v in meta.items()}
        return clean, (body or "").strip()
    if kind == "mcp":
        return normalize_mcp(spec), ""
    return normalize_component(spec, body), (body or "").strip()


def validate_capability(kind: str, name: str, spec: dict, body: str) -> list[str]:
    """返回校验错误列表；空列表表示合法。"""
    errs: list[str] = []
    try:
        _clean_name(name)
    except ValueError as e:
        errs.append(str(e))
    try:
        ns, nb = normalize_spec(kind, spec, body)
    except ValueError as e:
        errs.append(str(e))
        return errs
    if kind == "skill":
        if not ns.get("description"):
            errs.append("技能缺少 description")
        if not nb:
            errs.append("技能正文为空")
    elif kind == "component" and ns.get("type") == "prompt" and not ns.get("template"):
        errs.append("prompt 组件缺少 template")
    return errs


def _row(r: Any) -> dict:
    d = dict(r)
    try:
        d["spec"] = json.loads(d.get("spec") or "{}")
    except json.JSONDecodeError:
        d["spec"] = {}
    return d


def save_capability(
    kind: str,
    name: str,
    *,
    summary: str = "",
    spec: dict | None = None,
    body: str = "",
    source: str = "user",
    status: str = "active",
) -> dict:
    """新增或修订能力；同名同类型再存版本加 1。"""
    kind = (kind or "").strip().lower()
    if kind not in CAP_KINDS:
        raise ValueError(f"未知能力类型: {kind}")
    name = _clean_name(name)
    if status not in ("active", "draft", "disabled"):
        raise ValueError(f"非法状态: {status}")
    spec = dict(spec or {})
    if kind == "skill" and not spec.get("description") and summary:
        spec["description"] = summary
    spec2, body2 = normalize_spec(kind, spec, body or "")
    errs = validate_capability(kind, name, spec2, body2)
    if errs:
        raise ValueError("；".join(errs))
    summary = (summary or spec2.get("description") or "").strip()[:200]
    now = _now()
    with store._db() as conn:
        row = conn.execute(
            "SELECT * FROM capabilities WHERE kind=? AND name=? COLLATE NOCASE", (kind, name)
        ).fetchone()
        if row:
            cid = row["id"]
            conn.execute(
                "UPDATE capabilities SET version=version+1, summary=?, spec=?, body=?, source=?, status=?,"
                " updated_at=? WHERE id=?",
                (
                    summary or row["summary"],
                    json.dumps(spec2, ensure_ascii=False),
                    body2,
                    source or row["source"],
                    status,
                    now,
                    cid,
                ),
            )
        else:
            cid = _new_id("c")
            conn.execute(
                "INSERT INTO capabilities(id,kind,name,version,summary,spec,body,source,status,created_at,updated_at)"
                " VALUES(?,?,?,1,?,?,?,?,?,?,?)",
                (
                    cid,
                    kind,
                    name,
                    summary,
                    json.dumps(spec2, ensure_ascii=False),
                    body2,
                    source or "user",
                    status,
                    now,
                    now,
                ),
            )
    return get_capability(kind, cid)  # type: ignore[return-value]


def get_capability(kind: str, ref: str) -> dict | None:
    kind = (kind or "").strip().lower()
    ref = (ref or "").strip()
    if not ref or kind not in CAP_KINDS:
        return None
    with store._db() as conn:
        row = conn.execute(
            "SELECT * FROM capabilities WHERE kind=? AND (id=? OR name=? COLLATE NOCASE)"
            " ORDER BY (id=?) DESC LIMIT 1",
            (kind, ref, ref, ref),
        ).fetchone()
    return _row(row) if row else None


def list_capabilities(kind: str | None = None, status: str | None = None, limit: int = 500) -> list[dict]:
    sql = "SELECT * FROM capabilities WHERE 1=1"
    args: list[Any] = []
    if kind:
        sql += " AND kind=?"
        args.append(kind.strip().lower())
    if status:
        sql += " AND status=?"
        args.append(status)
    sql += " ORDER BY updated_at DESC, id LIMIT ?"
    args.append(int(limit))
    with store._db() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [_row(r) for r in rows]


def delete_capability(kind: str, ref: str) -> bool:
    c = get_capability(kind, ref)
    if not c:
        return False
    with store._db() as conn:
        conn.execute("DELETE FROM capabilities WHERE id=?", (c["id"],))
    return True


def set_capability_status(kind: str, ref: str, status: str) -> dict | None:
    c = get_capability(kind, ref)
    if not c:
        return None
    if status not in ("active", "draft", "disabled"):
        raise ValueError(f"非法状态: {status}")
    with store._db() as conn:
        conn.execute(
            "UPDATE capabilities SET status=?, updated_at=? WHERE id=?", (status, _now(), c["id"])
        )
    return get_capability(kind, c["id"])


# ---------- SKILL.md ----------

def _yaml_dump_value(v: Any) -> str:
    if isinstance(v, list):
        return "[" + ", ".join(_yaml_dump_value(x) for x in v) + "]"
    s = str(v)
    if not s or re.search(r"[:#\[\]{}&*!|>'\"%@`,]|^\s|\s$", s) or "\n" in s:
        return json.dumps(s, ensure_ascii=False)
    return s


def skill_to_markdown(cap: dict) -> str:
    spec = cap.get("spec") or {}
    lines = ["---", f"name: {_yaml_dump_value(cap['name'])}"]
    if spec.get("description"):
        lines.append(f"description: {_yaml_dump_value(spec['description'])}")
    if spec.get("license"):
        lines.append(f"license: {_yaml_dump_value(spec['license'])}")
    if spec.get("allowed_tools"):
        lines.append(f"allowed-tools: {_yaml_dump_value(spec['allowed_tools'])}")
    if spec.get("version"):
        lines.append(f"version: {_yaml_dump_value(spec['version'])}")
    for k, v in (spec.get("metadata") or {}).items():
        if k in ("name", "description", "license", "allowed_tools", "version"):
            continue
        lines.append(f"{k}: {_yaml_dump_value(v)}")
    lines.append("---")
    return "\n".join(lines) + "\n\n" + (cap.get("body") or "").strip() + "\n"


def _yaml_parse_value(raw: str) -> Any:
    s = raw.strip()
    if not s:
        return ""
    if s.startswith("[") and s.endswith("]"):
        try:
            v = json.loads(s)
            if isinstance(v, list):
                return [str(x) for x in v]
        except Exception:
            pass
        return [x.strip().strip("\"'") for x in s[1:-1].split(",") if x.strip()]
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        if s[0] == '"':
            try:
                return json.loads(s)
            except Exception:
                pass
        return s[1:-1]
    return s


def split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    text = (text or "").replace("\r\n", "\n")
    m = re.match(r"^---[ \t]*\n(.*?)\n---[ \t]*(?:\n(.*))?$", text, re.S)
    if not m:
        return {}, text.strip()
    meta: dict[str, Any] = {}
    for line in m.group(1).splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        meta[k.strip()] = _yaml_parse_value(v)
    return meta, (m.group(2) or "").strip()


def parse_skill_markdown(text: str) -> dict:
    meta, body = split_frontmatter(text)
    name = str(meta.get("name") or "").strip()
    if not name:
        m = re.search(r"^#\s+(.+)$", body, re.M)
        name = m.group(1).strip() if m else ""
    if not name:
        raise ValueError("SKILL.md 缺少 name")
    desc = str(meta.get("description") or meta.get("summary") or "").strip()
    spec: dict[str, Any] = {"description": desc}
    if meta.get("license"):
        spec["license"] = str(meta["license"])
    if meta.get("allowed-tools") or meta.get("allowed_tools"):
        raw = meta.get("allowed-tools") or meta.get("allowed_tools")
        spec["allowed_tools"] = raw if isinstance(raw, list) else [x.strip() for x in str(raw).split(",") if x.strip()]
    if meta.get("version") is not None:
        spec["version"] = str(meta["version"])
    known = {"name", "description", "summary", "license", "allowed-tools", "allowed_tools", "version"}
    extra = {k: str(v) for k, v in meta.items() if k not in known}
    if extra:
        spec["metadata"] = extra
    return {"kind": "skill", "name": name, "summary": desc, "spec": spec, "body": body}


# ---------- MCP ----------

def mcp_export_entry(spec: dict) -> dict:
    spec = normalize_mcp(spec)
    if spec["transport"] == "stdio":
        out: dict[str, Any] = {"command": spec["command"]}
        if spec.get("args"):
            out["args"] = spec["args"]
        if spec.get("env"):
            out["env"] = spec["env"]
        if spec.get("cwd"):
            out["cwd"] = spec["cwd"]
        return out
    out = {"type": spec["transport"], "url": spec["url"]}
    if spec.get("headers"):
        out["headers"] = spec["headers"]
    return out


def mcp_to_config(caps: list[dict]) -> dict:
    return {"mcpServers": {c["name"]: mcp_export_entry(c["spec"]) for c in caps}}


def parse_mcp_config(data: Any) -> list[dict]:
    """读取 mcpServers JSON（或单条目对象），转为可导入的能力条目列表。"""
    if not isinstance(data, dict):
        raise ValueError("MCP 配置须为 JSON 对象")
    servers = data.get("mcpServers") if isinstance(data.get("mcpServers"), dict) else None
    if servers is None:
        if data.get("name") and ("command" in data or "url" in data):
            servers = {str(data["name"]): {k: v for k, v in data.items() if k != "name"}}
        else:
            raise ValueError("缺少 mcpServers")
    items = []
    for name, raw in servers.items():
        if not isinstance(raw, dict):
            raise ValueError(f"MCP {name} 配置须为对象")
        spec = normalize_mcp(raw)
        desc = str(raw.get("description") or "").strip()
        items.append(
            {
                "kind": "mcp",
                "name": _clean_name(str(name)),
                "summary": desc or f"{spec['transport']} 服务",
                "spec": spec,
                "body": "",
            }
        )
    return items


# ---------- pattern 与总包 ----------

def pattern_to_markdown(p: dict) -> str:
    lines = ["---", f"pattern: {_yaml_dump_value(p['name'])}"]
    if p.get("summary"):
        lines.append(f"summary: {_yaml_dump_value(p['summary'])}")
    lines.append(f"version: {_yaml_dump_value(p.get('version', 1))}")
    lines.append("---")
    return "\n".join(lines) + "\n\n" + (p.get("body") or "").strip() + "\n"


def parse_pattern_markdown(text: str) -> dict:
    meta, body = split_frontmatter(text)
    name = str(meta.get("pattern") or meta.get("name") or "").strip()
    if not name:
        raise ValueError("pattern markdown 缺少 pattern 名称")
    if not body:
        raise ValueError("pattern markdown 正文为空")
    return {"name": name, "summary": str(meta.get("summary") or ""), "body": body}


def export_patterns(names: list[str] | None = None) -> list[dict]:
    if names:
        out = []
        for n in names:
            p = store.get_pattern(n)
            if not p:
                raise KeyError(f"pattern 不存在: {n}")
            out.append({k: p[k] for k in ("name", "summary", "body", "version", "source")})
        return out
    return [
        {k: p[k] for k in ("name", "summary", "body", "version", "source")}
        for p in store.list_patterns(100000)
    ]


def _cap_for_export(c: dict) -> dict:
    return {
        "kind": c["kind"],
        "name": c["name"],
        "version": c["version"],
        "summary": c["summary"],
        "spec": c["spec"],
        "body": c["body"],
        "source": c["source"],
        "status": c["status"],
    }


def export_bundle(kinds: list[str] | None = None, names: list[str] | None = None) -> dict:
    """导出总包：patterns + skills/mcp/components。"""
    want = [k.strip().lower() for k in (kinds or ["pattern", "skill", "mcp", "component"]) if k.strip()]
    alias = {"patterns": "pattern", "skills": "skill", "components": "component", "mcps": "mcp", "mcp_servers": "mcp"}
    want = [alias.get(k, k) for k in want]
    out: dict[str, Any] = {
        "omni_bundle": 1,
        "exported_at": _now(),
        "patterns": [],
        "skills": [],
        "mcp": [],
        "components": [],
    }
    name_set = set(names or [])
    if "pattern" in want:
        ps = export_patterns(None)
        if name_set:
            ps = [p for p in ps if p["name"] in name_set]
        out["patterns"] = ps
    for kind, key in (("skill", "skills"), ("mcp", "mcp"), ("component", "components")):
        if kind not in want:
            continue
        caps = list_capabilities(kind=kind, limit=100000)
        if name_set:
            caps = [c for c in caps if c["name"] in name_set]
        out[key] = [_cap_for_export(c) for c in caps]
    return out


def _unique_name(existing: set[str], base: str) -> str:
    for i in range(2, 1000):
        cand = f"{base}-{i}"
        if cand.lower() not in existing:
            return cand
    raise ValueError(f"无法为重名项 {base} 生成新名称")


def _import_caps(
    kind: str, items: list[Any], on_conflict: str, source: str, report: dict
) -> None:
    bucket = report[f"{kind}s" if kind != "mcp" else "mcp"]
    existing = {c["name"].lower() for c in list_capabilities(kind=kind, limit=100000)}
    for raw in items:
        try:
            if not isinstance(raw, dict):
                raise ValueError("条目须为对象")
            name = _clean_name(str(raw.get("name") or ""))
            summary = str(raw.get("summary") or "").strip()
            spec = raw.get("spec") if isinstance(raw.get("spec"), dict) else {}
            if kind == "mcp" and not spec:
                spec = {k: v for k, v in raw.items() if k not in ("kind", "name", "summary", "body", "version", "status", "source")}
            body = str(raw.get("body") or "")
            errs = validate_capability(kind, name, spec, body)
            if errs:
                raise ValueError("；".join(errs))
            conflict = name.lower() in existing
            if conflict and on_conflict == "skip":
                bucket["skipped"] += 1
                continue
            if conflict and on_conflict == "rename":
                old = name
                name = _unique_name(existing, name)
                bucket.setdefault("renamed", []).append(f"{old} -> {name}")
            saved = save_capability(kind, name, summary=summary, spec=spec, body=body, source=source, status="active")
            existing.add(saved["name"].lower())
            bucket["imported"] += 1
        except Exception as e:
            bucket["errors"].append(f"{raw.get('name') if isinstance(raw, dict) else '?'}: {e}")
            report["errors"].append(f"{kind}: {e}")


def import_bundle(bundle: dict, *, on_conflict: str = "skip", source: str = "import") -> dict:
    """导入总包。冲突策略：skip（默认）/ overwrite（覆盖并版本加 1）/ rename。"""
    if not isinstance(bundle, dict):
        raise ValueError("总包须为 JSON 对象")
    if on_conflict not in ("skip", "overwrite", "rename"):
        raise ValueError("on_conflict 须为 skip / overwrite / rename")
    report: dict[str, Any] = {
        "ok": True,
        "on_conflict": on_conflict,
        "patterns": {"imported": 0, "skipped": 0, "renamed": [], "errors": []},
        "skills": {"imported": 0, "skipped": 0, "renamed": [], "errors": []},
        "mcp": {"imported": 0, "skipped": 0, "renamed": [], "errors": []},
        "components": {"imported": 0, "skipped": 0, "renamed": [], "errors": []},
        "errors": [],
    }
    patterns = bundle.get("patterns") or []
    if not isinstance(patterns, list):
        raise ValueError("patterns 须为列表")
    existing_p = {p["name"].lower() for p in store.list_patterns(100000)}
    for raw in patterns:
        try:
            if not isinstance(raw, dict):
                raise ValueError("pattern 条目须为对象")
            name = str(raw.get("name") or "").strip()
            body = str(raw.get("body") or "").strip()
            summary = str(raw.get("summary") or "").strip()
            if not name or not body:
                raise ValueError("pattern 缺少 name 或 body")
            conflict = name.lower() in existing_p
            if conflict and on_conflict == "skip":
                report["patterns"]["skipped"] += 1
                continue
            if conflict and on_conflict == "rename":
                old = name
                name = _unique_name(existing_p, name)
                report["patterns"]["renamed"].append(f"{old} -> {name}")
            store.save_pattern(name, body, summary, source=source)
            existing_p.add(name.lower())
            report["patterns"]["imported"] += 1
        except Exception as e:
            report["patterns"]["errors"].append(f"{raw.get('name') if isinstance(raw, dict) else '?'}: {e}")
            report["errors"].append(f"pattern: {e}")

    _import_caps("skill", bundle.get("skills") or [], on_conflict, source, report)
    mcp_raw = bundle.get("mcp") or bundle.get("mcpServers") or []
    if isinstance(mcp_raw, dict):
        try:
            mcp_raw = parse_mcp_config({"mcpServers": mcp_raw})
        except Exception as e:
            mcp_raw = []
            report["errors"].append(f"mcp: {e}")
    _import_caps("mcp", mcp_raw, on_conflict, source, report)
    _import_caps("component", bundle.get("components") or [], on_conflict, source, report)
    report["ok"] = not report["errors"]
    return report


def import_text(text: str, *, on_conflict: str = "skip", source: str = "import") -> dict:
    """自动识别格式并导入：总包 JSON、mcpServers JSON、SKILL.md、pattern markdown、单个能力 JSON。"""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("导入内容为空")
    obj: Any = None
    parsed_json = True
    try:
        obj = json.loads(raw)
    except Exception:
        parsed_json = False

    if parsed_json:
        if isinstance(obj, list):
            # pattern 列表或能力条目列表
            if obj and isinstance(obj[0], dict) and str(obj[0].get("kind") or "") in CAP_KINDS:
                kind = str(obj[0]["kind"]).lower()
                key = {"skill": "skills", "mcp": "mcp", "component": "components"}[kind]
                return import_bundle({key: obj}, on_conflict=on_conflict, source=source)
            return import_bundle({"patterns": obj}, on_conflict=on_conflict, source=source)
        if not isinstance(obj, dict):
            raise ValueError("不支持的 JSON 结构")
        if "mcpServers" in obj and "omni_bundle" not in obj:
            items = parse_mcp_config(obj)
            return import_bundle({"mcp": items}, on_conflict=on_conflict, source=source)
        if any(k in obj for k in ("omni_bundle", "patterns", "skills", "components")) or (
            "mcp" in obj and isinstance(obj.get("mcp"), (list, dict))
        ):
            return import_bundle(obj, on_conflict=on_conflict, source=source)
        kind = str(obj.get("kind") or "").strip().lower()
        if kind in CAP_KINDS:
            key = {"skill": "skills", "mcp": "mcp", "component": "components"}[kind]
            return import_bundle({key: [obj]}, on_conflict=on_conflict, source=source)
        if obj.get("body") and obj.get("name") and not obj.get("spec"):
            return import_bundle({"patterns": [obj]}, on_conflict=on_conflict, source=source)
        if obj.get("name") and ("command" in obj or "url" in obj):
            items = parse_mcp_config(obj)
            return import_bundle({"mcp": items}, on_conflict=on_conflict, source=source)
        raise ValueError("无法识别的 JSON 导入格式")

    meta, body = split_frontmatter(raw)
    if "pattern" in meta:
        return import_bundle({"patterns": [parse_pattern_markdown(raw)]}, on_conflict=on_conflict, source=source)
    if "name" in meta and ("description" in meta or body):
        return import_bundle({"skills": [parse_skill_markdown(raw)]}, on_conflict=on_conflict, source=source)
    raise ValueError("无法识别的导入格式")
