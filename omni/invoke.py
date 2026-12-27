"""组件调用运行时：把注册的 http / command / prompt 组件变成 oct 可调用的工具。

http 组件支持模板参数（{{name}}）、环境变量（{{env.NAME}}）、JSON/form/raw 请求体、
同步 JSON/文本响应、二进制图片/音频/视频落库，以及异步任务轮询（poll）。
"""
from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from omni import config as cfg, store

DEFAULT_DONE = ["succeeded", "completed", "success", "done"]
DEFAULT_FAILED = ["failed", "error", "cancelled", "canceled"]
_MAX_BYTES = 50 * 1024 * 1024
_MAX_TEXT = 16000
_PH_RE = re.compile(r"\{\{\s*([A-Za-z0-9_\u4e00-\u9fff][A-Za-z0-9_.\-\u4e00-\u9fff]*)\s*\}\}")
_MISSING = object()


class InvokeError(RuntimeError):
    pass


def _path_get(obj: Any, path: str | None) -> Any:
    if not path:
        return obj
    cur = obj
    p = str(path).strip()
    if p.startswith("$."):
        p = p[2:]
    for part in p.split("."):
        if part == "":
            continue
        if isinstance(cur, dict):
            if part not in cur:
                return _MISSING
            cur = cur[part]
        elif isinstance(cur, list):
            try:
                idx = int(part)
            except ValueError:
                return _MISSING
            if idx < -len(cur) or idx >= len(cur):
                return _MISSING
            cur = cur[idx]
        else:
            return _MISSING
    return cur


def _runtime_env(user_id: int | None = 0) -> dict[str, str]:
    """组件运行环境：进程环境变量 + 当前登录用户自己的 API Key。

    models.json 中每个 provider 可声明 api_key_env（如 dashscope -> DASHSCOPE_API_KEY）；
    多用户场景下把当前用户在该 provider 下的 Key 填入同名变量，组件模板里的
    {{env.DASHSCOPE_API_KEY}} 因此按调用者身份解析。用户 Key 优先，未配置时回退进程环境。
    """
    env = dict(os.environ)
    if not user_id:
        return env
    try:
        from omni import auth

        reg = cfg.load_registry(user_id=int(user_id))
    except Exception:
        return env
    for pname, prov in (reg.providers or {}).items():
        var = str((prov or {}).get("api_key_env") or "").strip() if isinstance(prov, dict) else ""
        if not var:
            continue
        try:
            key = auth.resolve_user_key(int(user_id), pname)
        except Exception:
            key = ""
        if key:
            env[var] = key
    return env


def _resolve(name: str, ctx: dict) -> Any:
    if name.startswith("env."):
        var = name[4:]
        env = ctx.get("env")
        if isinstance(env, dict) and var in env:
            return env[var]
        if var not in os.environ:
            raise InvokeError(f"缺少环境变量: {var}")
        return os.environ[var]
    if name.startswith("response."):
        if "response" not in ctx:
            raise InvokeError(f"当前上下文无法引用 {name}")
        val = _path_get(ctx["response"], name[len("response."):])
        if val is _MISSING:
            raise InvokeError(f"响应中缺少字段: {name}")
        return val
    args = ctx.get("args") or {}
    if name in args:
        return args[name]
    val = _path_get(args, name)
    if val is _MISSING:
        raise InvokeError(f"缺少参数: {name}")
    return val


def render(value: Any, ctx: dict) -> Any:
    """递归渲染模板；整串只有一个占位符时保留原始类型。"""
    if isinstance(value, str):
        m = _PH_RE.fullmatch(value)
        if m:
            return _resolve(m.group(1), ctx)

        def sub(mt: re.Match) -> str:
            v = _resolve(mt.group(1), ctx)
            if isinstance(v, str):
                return v
            if isinstance(v, (dict, list)):
                return json.dumps(v, ensure_ascii=False)
            return str(v)

        return _PH_RE.sub(sub, value)
    if isinstance(value, list):
        return [render(v, ctx) for v in value]
    if isinstance(value, dict):
        return {str(k): render(v, ctx) for k, v in value.items()}
    return value


def _prepare_args(spec: dict, args: dict | None) -> dict[str, Any]:
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise InvokeError("args 须为对象")
    eff = dict(args)
    for name, d in (spec.get("inputs") or {}).items():
        if name not in eff:
            if "default" in d:
                eff[name] = d["default"]
            elif d.get("required"):
                raise InvokeError(f"缺少参数: {name}")
        if name in eff and d.get("enum") is not None and eff[name] not in d["enum"]:
            raise InvokeError(f"参数 {name} 取值不在允许范围: {d['enum']}")
    for name, d in (spec.get("inputs") or {}).items():
        if d.get("type") == "asset" and name in eff and eff[name] not in (None, ""):
            eff[name] = resolve_asset_value(eff[name], d.get("as") or "data_uri")
    return eff


_DEFAULT_MIME = {
    "image": "image/png", "audio": "audio/wav", "video": "video/mp4", "file": "application/octet-stream",
}
_MAT_EXT = {".jpe": ".jpg"}


def _asset_ext(a: dict, mime: str) -> str:
    meta = a.get("meta") or {}
    ext = os.path.splitext(str(meta.get("filename") or ""))[1]
    if not re.fullmatch(r"\.[A-Za-z0-9]{1,7}", ext or ""):
        ext = mimetypes.guess_extension(mime or "") or {
            "image": ".png", "audio": ".wav", "video": ".mp4"
        }.get(str(a.get("type") or ""), ".bin")
    return _MAT_EXT.get(ext.lower(), ext)


def materialize_asset(asset_id: str) -> str:
    """把素材内容落为带扩展名的本地文件并返回绝对路径。"""
    a = store.get_asset(asset_id)
    if not a:
        raise InvokeError(f"素材不存在: {asset_id}")
    data = store.asset_bytes(asset_id)
    meta = a.get("meta") or {}
    mime = meta.get("mime") or _DEFAULT_MIME.get(str(a.get("type")), "application/octet-stream")
    folder = cfg.DATA_DIR / "materialized"
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / f"{asset_id}{_asset_ext(a, mime)}"
    if not p.exists() or p.stat().st_size != len(data):
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(p)
    return str(p.resolve())


def resolve_asset_value(value: Any, mode: str = "data_uri") -> str:
    """把素材 ID（或 URL / data URI）解析为 data URI、本地文件路径或远端 URL。"""
    s = str(value or "").strip()
    if not s:
        raise InvokeError("素材参数为空")
    if mode not in ("data_uri", "path", "url"):
        raise InvokeError(f"不支持的素材解析模式: {mode}")
    if s.startswith(("http://", "https://")):
        if mode == "url":
            return s
        raw, ctype, _ = _fetch_media_url(s, {}, 120)
        folder = cfg.DATA_DIR / "materialized"
        folder.mkdir(parents=True, exist_ok=True)
        if mode == "path":
            ext = mimetypes.guess_extension(ctype or "") or ".bin"
            p = folder / f"url_{hashlib.sha256(s.encode('utf-8')).hexdigest()[:16]}{ext}"
            if not p.exists():
                p.write_bytes(raw)
            return str(p.resolve())
        return f"data:{ctype or 'application/octet-stream'};base64,{base64.b64encode(raw).decode()}"
    if s.startswith("data:"):
        if mode in ("data_uri", "url"):
            return s
        data = _decode_media_value(s, "base64") or b""
        mime = s[5:s.find(";")] if ";" in s else "application/octet-stream"
        ext = mimetypes.guess_extension(mime) or ".bin"
        folder = cfg.DATA_DIR / "materialized"
        folder.mkdir(parents=True, exist_ok=True)
        p = folder / f"data_{hashlib.sha256(data).hexdigest()[:16]}{ext}"
        if not p.exists():
            p.write_bytes(data)
        return str(p.resolve())
    a = store.get_asset(s)
    if not a:
        raise InvokeError(f"素材不存在: {s}")
    meta = a.get("meta") or {}
    if mode == "path":
        return materialize_asset(a["id"])
    if mode == "url" and meta.get("source_url"):
        return str(meta["source_url"])
    mime = meta.get("mime") or _DEFAULT_MIME.get(str(a.get("type")), "application/octet-stream")
    raw = store.asset_bytes(a["id"])
    return f"data:{mime};base64,{base64.b64encode(raw).decode()}"


_CALL_LOCK = threading.Lock()
_CALL_COUNTS: dict[tuple[str, str], int] = {}


def _enforce_call_limit(cap: dict, spec: dict, task_id: str | None, call_counts: dict | None) -> None:
    limit = spec.get("max_calls_per_task")
    if not limit or not task_id:
        return
    limit = int(limit)
    comp_key = str(cap.get("id") or cap.get("name") or "")
    with _CALL_LOCK:
        if call_counts is not None:
            used = int(call_counts.get(comp_key, 0))
            if used >= limit:
                raise InvokeError(f"组件 {cap.get('name')} 已达单任务调用上限 {limit} 次，已拦截以防止超额扣费")
            call_counts[comp_key] = used + 1
        else:
            k = (str(task_id), comp_key)
            used = _CALL_COUNTS.get(k, 0)
            if used >= limit:
                raise InvokeError(f"组件 {cap.get('name')} 已达单任务调用上限 {limit} 次，已拦截以防止超额扣费")
            _CALL_COUNTS[k] = used + 1


def _qval(v: Any) -> Any:
    if isinstance(v, (list, tuple)):
        return [_qval(x) for x in v]
    if isinstance(v, dict):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def _build_request(
    url: Any,
    method: str,
    *,
    headers: dict | None,
    params: dict | None,
    body: Any,
    body_type: str | None,
    ctx: dict,
    timeout: float,
) -> urllib.request.Request:
    url_s = str(render(url, ctx)).strip()
    parts = urllib.parse.urlsplit(url_s)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise InvokeError("URL 须为 http(s) 地址")
    query = render(params or {}, ctx)
    if not isinstance(query, dict):
        raise InvokeError("query/params 渲染结果须为对象")
    pairs = list(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
    for k, v in query.items():
        if v is None:
            continue
        pairs.append((str(k), _qval(v)))
    new_query = urllib.parse.urlencode(pairs, doseq=True)
    url_final = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))

    hdrs: dict[str, str] = {}
    rendered_headers = render(headers or {}, ctx)
    if not isinstance(rendered_headers, dict):
        raise InvokeError("headers 渲染结果须为对象")
    for k, v in rendered_headers.items():
        if v is None:
            continue
        sv = v if isinstance(v, str) else (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v))
        if "\r" in sv or "\n" in sv:
            raise InvokeError(f"请求头 {k} 含换行符")
        hdrs[str(k)] = sv

    data: bytes | None = None
    if body is not None:
        rb = render(body, ctx)
        bt = (body_type or ("json" if isinstance(body, (dict, list)) else "raw")).lower()
        if bt == "json":
            try:
                data = json.dumps(rb, ensure_ascii=False).encode("utf-8")
            except (TypeError, ValueError) as e:
                raise InvokeError(f"请求体无法序列化为 JSON: {e}")
            if not any(k.lower() == "content-type" for k in hdrs):
                hdrs["Content-Type"] = "application/json"
        elif bt == "form":
            if not isinstance(rb, dict):
                raise InvokeError("form 请求体须为对象")
            form_pairs: list[tuple[str, str]] = []
            for k, v in rb.items():
                if v is None:
                    continue
                vals = v if isinstance(v, (list, tuple)) else [v]
                for item in vals:
                    form_pairs.append((str(k), _qval(item)))
            data = urllib.parse.urlencode(form_pairs).encode("utf-8")
            if not any(k.lower() == "content-type" for k in hdrs):
                hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            if isinstance(rb, bytes):
                data = rb
            elif isinstance(rb, str):
                data = rb.encode("utf-8")
            else:
                data = json.dumps(rb, ensure_ascii=False).encode("utf-8")
    if not any(k.lower() == "user-agent" for k in hdrs):
        hdrs["User-Agent"] = "omni/1.0"
    # timeout is carried by urlopen; keep argument for interface symmetry
    _ = timeout
    return urllib.request.Request(url_final, data=data, headers=hdrs, method=method)


def _fetch(req: urllib.request.Request, timeout: float) -> tuple[int, Any, bytes]:
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(_MAX_BYTES + 1)
            if len(raw) > _MAX_BYTES:
                raise InvokeError(f"响应超过 {_MAX_BYTES} 字节上限")
            return int(resp.status), resp.headers, raw
    except urllib.error.HTTPError as e:
        try:
            snippet = e.read(600).decode("utf-8", "replace")
        except Exception:
            snippet = ""
        raise InvokeError(f"HTTP {e.code}: {snippet.strip()[:300]}")
    except urllib.error.URLError as e:
        raise InvokeError(f"请求失败: {e.reason}")
    except TimeoutError:
        raise InvokeError("请求超时")
    except OSError as e:
        raise InvokeError(f"网络错误: {e}")


def _truncate(text: str, limit: int = _MAX_TEXT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"…（已截断，共 {len(text)} 字）"


def _json_parse(raw: bytes, headers: Any) -> Any:
    ctype = headers.get_content_type() if headers is not None else ""
    stripped = raw[:64].lstrip()[:1]
    if "json" not in ctype and stripped not in (b"{", b"["):
        return _MISSING
    try:
        return json.loads(raw.decode(headers.get_content_charset() or "utf-8") if headers is not None else raw.decode("utf-8"))
    except Exception:
        return _MISSING


def _media_type_from_mime(ctype: str) -> str | None:
    c = (ctype or "").lower()
    if c.startswith("image/"):
        return "image"
    if c.startswith("audio/"):
        return "audio"
    if c.startswith("video/"):
        return "video"
    if c in ("application/octet-stream", "binary/octet-stream"):
        return "file"
    return None


def _clean_filename(name: str, fallback_ext: str = "") -> str:
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    base = re.sub(r"[^\w.\-\u4e00-\u9fff ]+", "_", base, flags=re.U).strip(" .")
    if not base:
        base = "media"
    if fallback_ext and "." not in base:
        base += fallback_ext
    return base[:80]


def _filename_from_headers(headers: Any) -> str:
    if headers is None:
        return ""
    cd = headers.get("Content-Disposition") or ""
    if not cd:
        return ""
    m = re.search(r"filename\*\s*=\s*(?:UTF-8'')?([^;]+)", cd, re.I)
    if m:
        try:
            return urllib.parse.unquote(m.group(1).strip().strip('"\''))
        except Exception:
            pass
    m = re.search(r'filename\s*=\s*"?([^";]+)"?', cd, re.I)
    return m.group(1).strip() if m else ""



def _decode_media_value(val: Any, encoding: str | None) -> bytes | None:
    """把响应中的媒体字段解码为字节；URL 返回 None 由调用方下载。"""
    if not isinstance(val, str):
        raise InvokeError("媒体字段须为字符串")
    s = val.strip()
    if s.startswith("data:"):
        m = re.match(r"data:([^;,]+)?(;base64)?,(.*)$", s, re.S)
        if not m:
            raise InvokeError("data URI 格式非法")
        payload = m.group(3)
        if m.group(2):
            try:
                return base64.b64decode(payload)
            except Exception as e:
                raise InvokeError(f"data URI base64 解码失败: {e}")
        return urllib.parse.unquote_to_bytes(payload)
    if encoding == "base64":
        try:
            s2 = re.sub(r"\s+", "", s)
            s2 += "=" * (-len(s2) % 4)
            return base64.b64decode(s2, validate=True)
        except Exception as e:
            raise InvokeError(f"base64 解码失败: {e}")
    return None


def _decode_b64_auto(val: str) -> bytes | None:
    s = re.sub(r"\s+", "", val)
    if len(s) < 8 or len(s) % 4 != 0:
        return None
    try:
        out = base64.b64decode(s, validate=True)
        return out if out else None
    except Exception:
        return None


def _fetch_media_url(url: str, headers: dict[str, str], timeout: float) -> tuple[bytes, str, Any]:
    req = urllib.request.Request(url, method="GET")
    for k, v in headers.items():
        if k.lower() in ("content-type", "content-length", "accept-encoding"):
            continue
        if "\r" in v or "\n" in v:
            raise InvokeError(f"请求头 {k} 含换行符")
        req.add_header(k, v)
    status, hdrs, raw = _fetch(req, timeout)
    ctype = hdrs.get_content_type() if hdrs is not None else ""
    if "json" in ctype:
        snippet = raw[:300].decode("utf-8", "replace")
        raise InvokeError(f"媒体地址返回 JSON 而非二进制: {snippet}")
    return raw, ctype, hdrs


def _run_poll(
    spec: dict,
    ctx: dict,
    first_json: Any,
    timeout: float,
    base_headers: dict[str, str],
) -> tuple[int, Any, Any]:
    p = spec["poll"]
    done = {str(x).lower() for x in (p.get("done") or DEFAULT_DONE)}
    failed = {str(x).lower() for x in (p.get("failed") or DEFAULT_FAILED)}
    deadline = time.monotonic() + float(p["max_wait"])
    cur = first_json
    last_status = 200
    while True:
        cur_ctx = dict(ctx)
        cur_ctx["response"] = cur
        if p.get("headers") is not None:
            ph = p["headers"]
        else:
            ph = {k: v for k, v in base_headers.items() if k.lower() != "content-type"}
        req = _build_request(
            p["url"],
            p["method"],
            headers=ph,
            params=p.get("params"),
            body=p.get("body"),
            body_type=p.get("body_type"),
            ctx=cur_ctx,
            timeout=timeout,
        )
        last_status, hdrs, raw = _fetch(req, timeout)
        obj = _json_parse(raw, hdrs)
        if obj is _MISSING:
            raise InvokeError("轮询响应不是 JSON")
        st = _path_get(obj, p["status_path"])
        if st is _MISSING:
            raise InvokeError(f"轮询响应缺少状态字段: {p['status_path']}")
        s = str(st).lower()
        if s in failed:
            raise InvokeError(f"异步任务失败: {s}")
        if s in done:
            if p.get("result_path"):
                res = _path_get(obj, p["result_path"])
                if res is _MISSING:
                    raise InvokeError(f"轮询结果缺少字段: {p['result_path']}")
                return last_status, obj, res
            return last_status, obj, obj
        cur = obj
        remain = deadline - time.monotonic()
        if remain <= 0:
            raise InvokeError(f"异步任务超时（{p['max_wait']} 秒）")
        time.sleep(min(float(p["interval"]), remain))


def _media_result(
    data: bytes,
    media_type: str,
    *,
    mime: str,
    filename: str,
    headers: Any = None,
    args: dict,
    spec: dict,
    task_id: str | None,
    meta_extra: dict | None,
    status: int,
    user_id: int = 0,
    component: dict,
    duration_ms: int,
    source_url: str = "",
) -> dict:
    resp_cfg = spec.get("response") or {}
    fname = resp_cfg.get("filename") or _filename_from_headers(headers) or filename
    if resp_cfg.get("filename"):
        fname = str(render(resp_cfg["filename"], {"args": args, "env": _runtime_env(user_id)}))
    ext = mimetypes.guess_extension(mime or "") or ""
    fname = _clean_filename(fname or f"media{ext}", ext)
    meta = dict(meta_extra or {})
    meta.update({"kind": "media", "title": fname, "filename": fname, "media_type": media_type, "mime": mime, "bytes": len(data)})
    if source_url:
        meta["source_url"] = source_url
    aid = store.put_asset(
        data,
        type=media_type,
        source="ai",
        state="已生成",
        task_id=task_id,
        meta=meta,
        user_id=int(user_id or 0),
    )
    summary = f"已生成 {media_type} 素材 {aid}：{fname}，{len(data)} 字节"
    return {
        "ok": True,
        "component": component,
        "status": status,
        "mime": mime,
        "asset_id": aid,
        "media": {"type": media_type, "filename": fname, "mime": mime, "bytes": len(data)},
        "text": summary,
        "duration_ms": duration_ms,
    }


def _invoke_http(
    cap: dict,
    spec: dict,
    args: dict,
    *,
    task_id: str | None,
    meta_extra: dict | None,
    user_id: int = 0,
    _prepared: bool = False,
) -> dict:
    t0 = time.perf_counter()
    comp = {"id": cap.get("id"), "name": cap.get("name"), "type": "http"}
    eff = args if _prepared else _prepare_args(spec, args)
    ctx: dict[str, Any] = {"args": eff, "env": _runtime_env(user_id)}
    timeout = float(spec.get("timeout") or 30)
    req = _build_request(
        spec["url"],
        spec.get("method") or "GET",
        headers=spec.get("headers"),
        params=spec.get("params"),
        body=spec.get("body"),
        body_type=spec.get("body_type"),
        ctx=ctx,
        timeout=timeout,
    )
    status, hdrs, raw = _fetch(req, timeout)
    parsed = _json_parse(raw, hdrs)
    final_payload: Any = parsed
    final_headers = hdrs
    final_status = status
    if spec.get("poll"):
        if parsed is _MISSING:
            raise InvokeError("启动异步任务需要 JSON 响应")
        base_headers = render(spec.get("headers") or {}, ctx)
        final_status, _envelope, final_payload = _run_poll(spec, ctx, parsed, timeout, base_headers)
    duration_ms = int((time.perf_counter() - t0) * 1000)

    resp_cfg = spec.get("response") or {}
    media_type = resp_cfg.get("media_type")
    ctype = final_headers.get_content_type() if final_headers is not None else ""

    # 1) 直接二进制响应（图片/音频/视频）
    mime_media = _media_type_from_mime(ctype)
    if final_payload is _MISSING and (media_type or mime_media):
        return _media_result(
            raw,
            media_type or mime_media or "file",
            mime=ctype or "application/octet-stream",
            filename="",
            headers=final_headers,
            args=eff,
            spec=spec,
            task_id=task_id,
            meta_extra=meta_extra,
            user_id=user_id,
            status=final_status,
            component=comp,
            duration_ms=duration_ms,
        )

    # 2) JSON/文本响应
    payload: Any = final_payload if final_payload is not _MISSING else raw.decode(final_headers.get_content_charset() or "utf-8", "replace") if final_headers is not None else raw.decode("utf-8", "replace")
    if resp_cfg.get("path"):
        val = _path_get(payload, resp_cfg["path"])
        if val is _MISSING:
            raise InvokeError(f"响应缺少字段: {resp_cfg['path']}")
        payload = val

    # 3) 从响应字段提取或下载媒体
    if media_type:
        mp = resp_cfg.get("media_path")
        if mp:
            mval = _path_get(payload, mp)
            if mval is _MISSING:
                raise InvokeError(f"响应缺少媒体字段: {mp}")
        else:
            mval = payload
        if not isinstance(mval, str):
            raise InvokeError("媒体字段须为字符串")
        mval = mval.strip()
        if mval.startswith(("http://", "https://")):
            if resp_cfg.get("headers") is not None:
                dl_headers_raw = resp_cfg["headers"]
            elif urllib.parse.urlsplit(mval).netloc.lower() == urllib.parse.urlsplit(req.full_url).netloc.lower():
                dl_headers_raw = spec.get("headers")
            else:
                dl_headers_raw = {}
            dl_headers = {str(k): str(v) for k, v in render(dl_headers_raw or {}, ctx).items() if v is not None}
            dl_raw, dl_ctype, dl_hdrs = _fetch_media_url(mval, dl_headers, timeout)
            mime = dl_ctype if dl_ctype and dl_ctype != "application/octet-stream" else (mimetypes.guess_type(urllib.parse.urlsplit(mval).path)[0] or "application/octet-stream")
            return _media_result(
                dl_raw,
                media_type,
                mime=mime,
                filename=urllib.parse.unquote(urllib.parse.urlsplit(mval).path.rsplit("/", 1)[-1]),
                headers=dl_hdrs,
                args=eff,
                spec=spec,
                task_id=task_id,
                meta_extra=meta_extra,
                user_id=user_id,
                status=final_status,
                component=comp,
                duration_ms=int((time.perf_counter() - t0) * 1000),
                source_url=mval,
            )
        if mval.startswith("data:"):
            data = _decode_media_value(mval, "base64")
            if data is None:
                raise InvokeError("data URI 解码失败")
        else:
            data = _decode_media_value(mval, "base64") if resp_cfg.get("encoding") == "base64" else None
            if data is None:
                data = _decode_b64_auto(mval)
            if data is None:
                raise InvokeError("媒体字段既不是 URL 也不是可解码的 base64")
        mime = mimetypes.guess_type(resp_cfg.get("filename") or "")[0] or {
            "image": "image/png", "audio": "audio/mpeg", "video": "video/mp4", "file": "application/octet-stream"
        }.get(media_type, "application/octet-stream")
        return _media_result(
            data,
            media_type,
            mime=mime,
            filename="",
            headers=None,
            args=eff,
            spec=spec,
            task_id=task_id,
            meta_extra=meta_extra,
            user_id=user_id,
            status=final_status,
            component=comp,
            duration_ms=int((time.perf_counter() - t0) * 1000),
        )

    if isinstance(payload, (dict, list)):
        text = json.dumps(payload, ensure_ascii=False, indent=2)
    else:
        text = "" if payload is None else str(payload)
    return {
        "ok": True,
        "component": comp,
        "status": final_status,
        "mime": ctype or "text/plain",
        "text": _truncate(text),
        "duration_ms": int((time.perf_counter() - t0) * 1000),
    }


def _invoke_command(
    cap: dict,
    spec: dict,
    args: dict,
    *,
    task_id: str | None = None,
    meta_extra: dict | None = None,
    user_id: int = 0,
    _prepared: bool = False,
) -> dict:
    t0 = time.perf_counter()
    eff = args if _prepared else _prepare_args(spec, args)
    ctx: dict[str, Any] = {"args": eff, "env": _runtime_env(user_id)}
    cmd = str(render(spec.get("command") or "", ctx)).strip()
    if not cmd:
        raise InvokeError("命令为空")
    argv = [cmd]
    for a in (spec.get("args") or []):
        v = render(a, ctx)
        argv.append(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))
    env = dict(os.environ)
    env["OMNI_DATA_DIR"] = str(cfg.DATA_DIR)
    if task_id:
        env["OMNI_TASK_ID"] = str(task_id)
    if user_id:
        env["OMNI_USER_ID"] = str(user_id)
    rendered_env = render(spec.get("env") or {}, ctx)
    if isinstance(rendered_env, dict):
        for k, v in rendered_env.items():
            if v is not None:
                env[str(k)] = str(v)
    cwd = None
    if spec.get("cwd"):
        cwd_path = Path(str(render(spec["cwd"], ctx)))
        if not cwd_path.is_absolute():
            cwd_path = cfg.ROOT / cwd_path
        if not cwd_path.is_dir():
            raise InvokeError(f"cwd 不存在: {cwd_path}")
        cwd = str(cwd_path)
    timeout = float(spec.get("timeout") or 30)
    try:
        cp = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise InvokeError(f"命令超时（{timeout} 秒）")
    except OSError as e:
        raise InvokeError(f"命令启动失败: {e}")
    stdout = cp.stdout.decode("utf-8", "replace").strip()
    stderr = cp.stderr.decode("utf-8", "replace").strip()
    if cp.returncode != 0:
        detail = (stderr or stdout)[-800:]
        raise InvokeError(f"命令退出码 {cp.returncode}: {detail}")
    duration_ms = int((time.perf_counter() - t0) * 1000)
    if spec.get("output_file"):
        out_file = str(render(spec["output_file"], ctx)).strip()
        base = Path(cwd) if cwd else Path(cfg.ROOT)
        p = Path(out_file)
        if not p.is_absolute():
            p = base / p
        p = p.resolve()
        if not p.is_file():
            raise InvokeError(f"命令未生成声明的输出文件: {p}")
        size = p.stat().st_size
        if size <= 0 or size > 256 * 1024 * 1024:
            raise InvokeError(f"输出文件大小超出允许范围（{size} 字节）: {p}")
        mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        media_type = spec.get("output_media_type") or _media_type_from_mime(mime) or "file"
        fname = str(spec.get("output_filename") or p.name)
        res = _media_result(
            p.read_bytes(),
            media_type,
            mime=mime,
            filename=fname,
            headers=None,
            args=eff,
            spec=spec,
            task_id=task_id,
            meta_extra=meta_extra,
            user_id=user_id,
            status=cp.returncode,
            component={"id": cap.get("id"), "name": cap.get("name"), "type": "command"},
            duration_ms=duration_ms,
        )
        if stdout:
            res["text"] = _truncate(res["text"] + "\n" + stdout)
        if stderr:
            res["stderr"] = _truncate(stderr, 2000)
        return res
    return {
        "ok": True,
        "component": {"id": cap.get("id"), "name": cap.get("name"), "type": "command"},
        "status": 0,
        "mime": "text/plain",
        "text": _truncate(stdout),
        "stderr": _truncate(stderr, 2000) if stderr else "",
        "duration_ms": int((time.perf_counter() - t0) * 1000),
    }


def _invoke_prompt(cap: dict, spec: dict, args: dict, *, _prepared: bool = False, user_id: int = 0) -> dict:
    t0 = time.perf_counter()
    eff = args if _prepared else _prepare_args(spec, args)
    ctx: dict[str, Any] = {"args": eff, "env": _runtime_env(user_id)}
    text = str(render(spec.get("template") or cap.get("body") or "", ctx))
    return {
        "ok": True,
        "component": {"id": cap.get("id"), "name": cap.get("name"), "type": "prompt"},
        "status": 0,
        "mime": "text/plain",
        "text": _truncate(text),
        "duration_ms": int((time.perf_counter() - t0) * 1000),
    }


def invoke_component(
    cap: dict | str,
    args: dict | None = None,
    *,
    task_id: str | None = None,
    meta_extra: dict | None = None,
    call_counts: dict | None = None,
    user_id: int = 0,
) -> dict:
    """调用一个组件。cap 可为能力对象或组件名称/ID。"""
    from omni import capabilities

    if isinstance(cap, str):
        found = capabilities.get_capability("component", cap)
        if not found:
            raise InvokeError(f"组件不存在: {cap}")
        cap = found
    if not isinstance(cap, dict) or cap.get("kind") != "component":
        raise InvokeError("只能调用 component 类型的能力")
    spec = cap.get("spec") or {}
    ctype = str(spec.get("type") or "").lower()
    store.init_db()
    # 参数与资产解析先行（格式错误不消耗调用配额），再执行单任务次数硬闸门
    checked_args = _prepare_args(spec, args or {})
    _enforce_call_limit(cap, spec, task_id, call_counts)
    if ctype == "http":
        return _invoke_http(
            cap, spec, checked_args, task_id=task_id, meta_extra=meta_extra, user_id=user_id, _prepared=True
        )
    if ctype == "command":
        return _invoke_command(
            cap, spec, checked_args, task_id=task_id, meta_extra=meta_extra, user_id=user_id, _prepared=True
        )
    if ctype == "prompt":
        return _invoke_prompt(cap, spec, checked_args, _prepared=True, user_id=user_id)
    raise InvokeError(f"不支持的组件类型: {ctype}")


def _collect_placeholders(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        for m in _PH_RE.finditer(value):
            name = m.group(1)
            if not name.startswith(("env.", "response.")) and name not in out:
                out.append(name)
    elif isinstance(value, list):
        for v in value:
            _collect_placeholders(v, out)
    elif isinstance(value, dict):
        for v in value.values():
            _collect_placeholders(v, out)


def describe_inputs(cap: dict) -> list[dict]:
    """列出组件可接收的参数：显式 inputs 加上模板中推断出的占位符。"""
    spec = cap.get("spec") or {}
    explicit = spec.get("inputs") or {}
    found: list[str] = []
    for key in ("url", "template", "command"):
        _collect_placeholders(spec.get(key), found)
    for key in ("args", "env", "headers", "params", "body"):
        _collect_placeholders(spec.get(key), found)
    p = spec.get("poll") or {}
    if isinstance(p, dict):
        for key in ("url", "headers", "params", "body"):
            _collect_placeholders(p.get(key), found)
    resp = spec.get("response") or {}
    if isinstance(resp, dict):
        for key in ("filename", "headers"):
            _collect_placeholders(resp.get(key), found)
    out: list[dict] = []
    for name, d in explicit.items():
        item: dict[str, Any] = {
            "name": name,
            "description": d.get("description") or "",
            "required": bool(d.get("required")),
            "explicit": True,
        }
        if "default" in d:
            item["default"] = d["default"]
        if "enum" in d:
            item["enum"] = d["enum"]
        if d.get("type"):
            item["type"] = d["type"]
        if d.get("as"):
            item["as"] = d["as"]
        out.append(item)
    for name in found:
        if name in explicit:
            continue
        out.append({"name": name, "description": "模板占位符", "required": False, "explicit": False})
    return out
