"""Web 服务：标准库 http.server，账号登录 + 多用户 API Key + 单页前端。"""
from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from omni import auth, capabilities, collect, config as cfg
from omni import canvas, evolve, feed, graph_runner, intel, invoke, orchestrator, store, tokens, workspace

STATIC_DIR = Path(__file__).resolve().parent / "static"
COOKIE_NAME = "omni_session"
CSRF_HEADER = "X-Requested-With"
CSRF_VALUE = "omni"
LOGIN_WINDOW = 300.0
LOGIN_MAX_FAILS = 5

_login_fails: dict[str, list[float]] = {}
_login_lock = threading.Lock()


def path_query(raw_path: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(raw_path).query)


def _opt_int(v) -> int | None:
    if v in (None, ""):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _safe_next(raw: str) -> str:
    nxt = (raw or "").strip()
    if nxt.startswith("/") and not nxt.startswith("//") and not nxt.startswith("/" + chr(92)):
        if nxt.split("?", 1)[0] in ("/omni", "/omni/", "/omni/index.html", "/"):
            return nxt
        if nxt.startswith("/omni"):
            return "/omni"
    return "/omni"


def _login_wait(ip: str) -> int:
    """同一 IP 连续登录失败过多时返回剩余等待秒数，否则 0。"""
    now = time.time()
    with _login_lock:
        ts = [t for t in _login_fails.get(ip, []) if now - t < LOGIN_WINDOW]
        if ts:
            _login_fails[ip] = ts
        else:
            _login_fails.pop(ip, None)
        if len(ts) >= LOGIN_MAX_FAILS:
            return max(1, int(LOGIN_WINDOW - (now - ts[-LOGIN_MAX_FAILS])))
    return 0


def _login_fail(ip: str) -> None:
    with _login_lock:
        _login_fails.setdefault(ip, []).append(time.time())


def _login_ok(ip: str) -> None:
    with _login_lock:
        _login_fails.pop(ip, None)


def _meta() -> dict:
    """策略元信息：档位评审数、维度权重、及格线、预算与静默时长。"""
    try:
        policy = cfg.load_policy()
    except Exception:
        policy = {}
    dials = {
        k: int((v or {}).get("evaluators") or 0)
        for k, v in (policy.get("dials") or {}).items()
        if isinstance(v, dict)
    }
    evaluators = [
        {
            "dimension": str(e.get("dimension") or ""),
            "weight": e.get("weight"),
            "tier": str(e.get("tier") or ""),
        }
        for e in (policy.get("evaluators") or [])
        if isinstance(e, dict)
    ]
    budget = policy.get("budget") or {}
    return {
        "dials": dials,
        "evaluators": evaluators,
        "pass": policy.get("pass", 7.0),
        "budget": {
            "default_tokens": budget.get("default_tokens"),
            "warn_ratio": budget.get("warn_ratio", 0.8),
        },
    }


def _ask_of(t: dict) -> dict:
    try:
        options = json.loads(t.get("options") or "[]")
    except (TypeError, ValueError):
        options = []
    return {"options": options if isinstance(options, list) else [], "recommended": t.get("recommended") or ""}


def _public(t: dict) -> dict:
    out = dict(t)
    out.pop("checkpoint", None)
    out.pop("options", None)
    out.pop("recommended", None)
    out.pop("user_id", None)
    out["ask"] = _ask_of(t)
    return out


def task_detail(task_id: str, user_id: int | None = None) -> dict | None:
    t = store.get_task(task_id)
    if not t:
        return None
    if user_id is not None and int(t.get("user_id") or 0) != int(user_id):
        return None
    artifact = None
    if t.get("artifact_asset"):
        a = store.get_asset(t["artifact_asset"])
        if a:
            meta = a["meta"]
            artifact = {
                "id": a["id"],
                "state": a["state"],
                "meta": meta,
                "type": a.get("type") or "text",
                "media": meta.get("media_type") or "",
                "filename": meta.get("filename") or "",
                "raw_url": f"/api/assets/{a['id']}/raw",
                "text": store.asset_text(a["id"]),
            }
    decisions = store.task_decisions(task_id)
    pause_kind = (t.get("pause_kind") or "") if t.get("status") == "waiting" else ""
    if t.get("status") == "waiting" and not pause_kind:
        for d in reversed(decisions):
            if d["dtype"] == "ask_user":
                pause_kind = d["choice"]
                break
    assets = []
    for a in store.list_task_assets(task_id):
        meta = a.get("meta") or {}
        if a["source"] == "user":
            continue
        text = store.asset_text(a["id"])
        assets.append(
            {
                "id": a["id"],
                "state": a["state"],
                "source": a["source"],
                "kind": meta.get("kind") or "",
                "title": meta.get("title") or "",
                "chars": meta.get("chars") or len(text),
                "compressed": bool(meta.get("digest")),
                "final": bool(meta.get("final")) or (t.get("artifact_asset") == a["id"]),
                "tokens": meta.get("tokens"),
                "state": a.get("state") or "",
                "round": meta.get("round"),
                "parent": a.get("parent_id") or "",
                "model": meta.get("model") or "",
                "type": a.get("type") or "text",
                "media": meta.get("media_type") or "",
                "filename": meta.get("filename") or "",
                "raw_url": f"/api/assets/{a['id']}/raw",
                "score": meta.get("score"),
            }
        )
    return {
        "task": _public(t),
        "decisions": decisions,
        "evals": store.task_evals(task_id),
        "artifact": artifact,
        "assets": assets,
        "pause_kind": pause_kind,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "omni"
    sys_version = ""

    def log_message(self, fmt, *args):  # 静默访问日志
        return

    # ---------- 基础响应 ----------

    def _common_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")

    def _json(self, code: int, obj, headers: dict | None = None) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self._common_headers()
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _bytes(self, code: int, data: bytes, ctype: str, headers: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self._common_headers()
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location: str, headers: dict | None = None) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self._common_headers()
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()

    # ---------- 会话 ----------

    def _cookie(self, name: str) -> str:
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                if k.strip() == name:
                    return v.strip()
        return ""

    def _session_token(self) -> str:
        return self._cookie(COOKIE_NAME)

    def _user(self) -> dict | None:
        token = self._session_token()
        if not token:
            return None
        try:
            return auth.session_user(token)
        except Exception:
            return None

    def _client_ip(self) -> str:
        xff = (self.headers.get("X-Forwarded-For") or "").strip()
        if xff:
            return xff.split(",")[0].strip()[:64]
        try:
            return str(self.client_address[0])[:64]
        except Exception:
            return ""

    def _is_https(self) -> bool:
        return (self.headers.get("X-Forwarded-Proto") or "").strip().lower() == "https"

    def _cookie_header(self, token: str, max_age: int) -> str:
        parts = [f"{COOKIE_NAME}={token}", "Path=/", "HttpOnly", "SameSite=Lax", f"Max-Age={int(max_age)}"]
        if self._is_https():
            parts.append("Secure")
        return "; ".join(parts)

    def _me_payload(self, user: dict) -> dict:
        uid = int(user["id"])
        return {
            "user": user,
            "providers": cfg.list_provider_info(),
            "key_counts": auth.key_counts(uid),
        }

    # ---------- 令牌 / 采集 / 分发 公共助手 ----------

    def _read_json_body(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            return None
        if length < 0 or length > 50 * 1024 * 1024:
            return None
        if length == 0:
            return {}
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except Exception:
            return None
        return body if isinstance(body, dict) else None

    def _bearer_token(self) -> str:
        authz = (self.headers.get("Authorization") or "").strip()
        if authz.lower().startswith("bearer "):
            return authz[7:].strip()
        return ""

    def _bridge_token_row(self) -> dict | None:
        raw = (self.headers.get("X-Omni-Bridge-Token") or "").strip() or self._bearer_token()
        if not raw:
            return None
        row = tokens.verify_token(raw)
        if not row or not tokens.has_scope(row, "bridge"):
            return None
        return row

    @staticmethod
    def _cors_headers() -> dict:
        return {"Access-Control-Allow-Origin": "*"}

    def do_OPTIONS(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path.startswith("/api/collect/bridge/") or path.startswith("/api/feed/"):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Content-Type, Authorization, X-Omni-Bridge-Token, X-Requested-With",
            )
            self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ---------- 页面 ----------

    def _intel_list_items(self) -> None:
        q = path_query(self.path)
        days_raw = (q.get("days") or [""])[0]
        try:
            days = float(days_raw) if days_raw and days_raw != "0" else None
        except ValueError:
            days = None
        off_raw = (q.get("official") or [""])[0].strip().lower()
        official = True if off_raw in ("1", "true", "yes") else None
        page = _opt_int((q.get("page") or ["1"])[0]) or 1
        page_size = _opt_int((q.get("page_size") or ["20"])[0]) or 20
        res = intel.list_items(
            company=(q.get("company") or [""])[0],
            category=(q.get("category") or [""])[0],
            q=(q.get("q") or [""])[0],
            tag=(q.get("tag") or [""])[0],
            days=days,
            official=official,
            sort=(q.get("sort") or ["latest"])[0],
            page=page,
            page_size=page_size,
        )
        res["ok"] = True
        return self._json(200, res)

    def _page(self, name: str) -> None:
        f = STATIC_DIR / name
        if not f.exists():
            return self._json(500, {"error": f"{name} missing"})
        return self._bytes(200, f.read_bytes(), "text/html; charset=utf-8")

    # ---------- GET ----------

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        user = self._user()

        if path == "/login":
            nxt = _safe_next((path_query(self.path).get("next") or [""])[0])
            if user:
                return self._redirect(nxt)
            return self._page("login.html")
        if path in ("/", "/index.html", "/intel", "/intel/"):
            return self._page("intel.html")
        if path in ("/omni", "/omni/", "/omni/index.html"):
            if not user:
                return self._redirect("/login?next=/omni")
            return self._page("index.html")
        if path == "/api/intel/overview":
            return self._json(200, intel.overview())
        if path == "/api/intel/digest/latest":
            return self._json(200, {"ok": True, "digest": intel.get_latest_digest(), "status": intel.daily_status()})
        if path == "/api/intel/digests":
            qd = path_query(self.path)
            lim = _opt_int((qd.get("limit") or ["14"])[0]) or 14
            full = (qd.get("full") or ["1"])[0] not in ("0", "false")
            return self._json(200, {"ok": True, "digests": intel.list_digests(lim, with_markdown=full),
                                    "status": intel.daily_status()})
        if path == "/api/intel/digest/status":
            return self._json(200, intel.daily_status())
        if path.startswith("/api/intel/digests/"):
            d = intel.get_digest(path.rsplit("/", 1)[1])
            if d is None:
                return self._json(404, {"error": "not found"})
            return self._json(200, {"ok": True, "digest": d})
        if path == "/api/intel/companies":
            return self._json(200, {"ok": True, "companies": intel.list_companies_stats(), "categories": intel.CATEGORIES})
        if path == "/api/intel/items":
            return self._intel_list_items()
        if path.startswith("/api/intel/items/"):
            item = intel.get_item(path.rsplit("/", 1)[1], increment=True)
            if item is None:
                return self._json(404, {"error": "not found"})
            return self._json(200, {"ok": True, "item": item})
        if not path.startswith("/api/"):
            return self._json(404, {"error": "not found"})

        # 令牌鉴权的机器接口（也允许已登录会话访问）
        if path == "/api/feed/pull":
            return self._feed_pull()
        if path == "/api/collect/bridge/status":
            return self._bridge_status()
        if path == "/api/auth/me":
            if not user:
                return self._json(401, {"error": "未登录", "login": True})
            return self._json(200, self._me_payload(user))
        if path == "/api/intel/sources":
            if not user:
                return self._json(401, {"error": "未登录", "login": True})
            return self._json(200, {"ok": True, "sources": intel.list_sources(), "logs": intel.sync_logs(12),
                                    "running": intel.sync_running_state()})
        if path == "/api/intel/sync-status":
            if not user:
                return self._json(401, {"error": "未登录", "login": True})
            return self._json(200, {"ok": True, "running": intel.sync_running_state()})
        if not user:
            return self._json(401, {"error": "未登录", "login": True})
        uid = int(user["id"])

        if path == "/api/collect" or path.startswith("/api/collect/"):
            return self._collect_get(path, uid)
        if path.startswith("/api/feed/"):
            return self._feed_get(path, uid)
        if path == "/api/tokens":
            return self._json(200, {"tokens": tokens.list_tokens(uid)})

        if path == "/api/tasks":
            return self._json(200, {"tasks": [_public(t) for t in store.list_tasks(100, user_id=uid)]})
        if path.startswith("/api/tasks/"):
            detail = task_detail(path.rsplit("/", 1)[1], user_id=uid)
            if detail is None:
                return self._json(404, {"error": "not found"})
            return self._json(200, detail)
        if path == "/api/assets":
            return self._json(200, {"assets": store.list_assets(200, user_id=uid)})
        if path == "/api/patterns":
            return self._json(200, {"patterns": store.list_patterns(200)})
        if path == "/api/caps":
            query = path_query(self.path)
            kind = (query.get("kind") or [""])[0].strip().lower() or None
            caps = capabilities.list_capabilities(kind=kind)
            for c in caps:
                if c.get("kind") == "component":
                    try:
                        c["ports"] = canvas.capability_ports(c)
                        c["inputs"] = invoke.describe_inputs(c)
                    except Exception:
                        pass
            return self._json(200, {"capabilities": caps})
        if path == "/api/export":
            query = path_query(self.path)
            kinds_raw = (query.get("kinds") or [""])[0]
            names_raw = (query.get("names") or [""])[0]
            kinds = [k for k in kinds_raw.split(",") if k.strip()] or None
            names = [n for n in names_raw.split(",") if n.strip()] or None
            try:
                return self._json(200, capabilities.export_bundle(kinds=kinds, names=names))
            except KeyError as e:
                return self._json(404, {"error": str(e)})
        if path == "/api/evolutions":
            return self._json(200, {"evolutions": evolve.list_evolutions(100)})
        if path == "/api/canvases":
            return self._json(200, {"canvases": canvas.list_canvases(uid)})
        if path.startswith("/api/canvases/"):
            return self._canvas_get(path, uid)
        if path == "/api/contracts":
            return self._json(200, {"contracts": canvas.list_contracts()})
        if path == "/api/port-types":
            return self._json(200, {"port_types": canvas.list_port_types(uid)})
        if path == "/api/templates":
            query = path_query(self.path)
            kind = (query.get("kind") or [""])[0].strip() or None
            scope_f = (query.get("scope") or [""])[0].strip() or None
            return self._json(
                200, {"templates": canvas.list_templates(owner_id=uid, kind=kind, scope=scope_f)}
            )
        if path.startswith("/api/templates/"):
            tid = path[len("/api/templates/"):].strip("/")
            if not tid or "/" in tid:
                return self._json(404, {"error": "not found"})
            ver = _opt_int((path_query(self.path).get("version") or [""])[0])
            tpl = canvas.get_template(tid, owner_id=uid, version=ver)
            if not tpl:
                return self._json(404, {"error": "not found"})
            return self._json(200, {"template": tpl})
        if path == "/api/workspace":
            rel = (path_query(self.path).get("path") or [""])[0]
            try:
                return self._json(200, {"workspace": workspace.list_dir(rel)})
            except workspace.WorkspaceError as e:
                return self._json(400, {"error": str(e)})
        if path == "/api/workspace/download":
            rel = (path_query(self.path).get("path") or [""])[0]
            try:
                fpath, name, mime, _size = workspace.file_for_download(rel)
                data = fpath.read_bytes()
            except workspace.WorkspaceError as e:
                return self._json(400, {"error": str(e)})
            except OSError as e:
                return self._json(500, {"error": f"读取失败: {e}"})
            disp = f"attachment; filename*=UTF-8''{quote(name)}"
            return self._bytes(200, data, mime, {"Content-Disposition": disp})
        if path == "/api/overview":
            return self._json(
                200,
                {
                    "stats": store.overview(user_id=uid),
                    "memory": store.list_memory(30, user_id=uid),
                    "meta": _meta(),
                },
            )
        if path == "/api/memory":
            raw_limit = (path_query(self.path).get("limit") or ["50"])[0]
            try:
                limit = max(1, min(200, int(raw_limit)))
            except ValueError:
                limit = 50
            return self._json(200, {"memory": store.list_memory(limit, user_id=uid)})
        if path == "/api/keys":
            return self._json(200, {"keys": auth.list_api_keys(uid)})
        if path == "/api/providers":
            return self._json(200, {"providers": cfg.list_provider_info()})
        if path == "/api/users":
            if not user.get("is_admin"):
                return self._json(403, {"error": "需要管理员权限"})
            return self._json(200, {"users": auth.list_users()})
        if path.startswith("/api/assets/") and path.endswith("/raw"):
            aid = path[len("/api/assets/"):-len("/raw")]
            a = store.get_asset(aid)
            if not a or int(a.get("user_id") or 0) != uid:
                return self._json(404, {"error": "not found"})
            meta = a["meta"]
            mime = meta.get("mime") or (
                "text/plain; charset=utf-8" if a.get("type") == "text" else "application/octet-stream"
            )
            fname = meta.get("filename") or meta.get("title") or aid
            disp = f"inline; filename*=UTF-8''{quote(fname)}"
            return self._bytes(
                200, store.asset_bytes(aid), mime, {"Content-Disposition": disp}
            )
        if path.startswith("/api/assets/"):
            a = store.get_asset(path.rsplit("/", 1)[1])
            if not a or int(a.get("user_id") or 0) != uid:
                return self._json(404, {"error": "not found"})
            meta = a["meta"]
            return self._json(
                200,
                {
                    "id": a["id"],
                    "state": a["state"],
                    "meta": meta,
                    "type": a.get("type") or "text",
                    "media": meta.get("media_type") or "",
                    "filename": meta.get("filename") or "",
                    "raw_url": f"/api/assets/{a['id']}/raw",
                    "text": store.asset_text(a["id"]),
                },
            )
        return self._json(404, {"error": "not found"})

    # ---------- 上传 ----------

    def _workspace_upload(self) -> None:
        query = path_query(self.path)
        dir_rel = (query.get("dir") or [""])[0]
        name = (query.get("name") or [""])[0]
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._json(400, {"error": "Content-Length 非法"})
        if length <= 0:
            return self._json(400, {"error": "文件为空"})
        if length > workspace.MAX_UPLOAD:
            limit_mb = workspace.MAX_UPLOAD // (1024 * 1024)
            return self._json(413, {"error": f"文件超过上限 {limit_mb} MB"})
        try:
            workspace.safe_upload_name(name)
        except workspace.WorkspaceError as e:
            return self._json(400, {"error": str(e)})
        cfg.DATA_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(cfg.DATA_DIR), prefix=".upload-")
        tmp_path = Path(tmp)
        try:
            remaining = length
            with os.fdopen(fd, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
            if remaining != 0:
                return self._json(400, {"error": "上传中断"})
            res = workspace.upload_path(dir_rel, name, tmp_path)
        except workspace.WorkspaceError as e:
            return self._json(400, {"error": str(e)})
        except OSError as e:
            return self._json(500, {"error": f"写入失败: {e}"})
        finally:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
        return self._json(200, {"file": res})

    # ---------- 画布与模板 ----------

    def _canvas_get(self, path: str, uid: int) -> None:
        rest = path[len("/api/canvases/"):].strip("/")
        parts = rest.split("/")
        cid = parts[0]
        try:
            if len(parts) == 1:
                ver = _opt_int((path_query(self.path).get("version") or [""])[0])
                cv = canvas.get_canvas(cid, uid, version=ver)
                val = canvas.validate_graph(
                    cv["graph"],
                    owner_id=uid or None,
                    contract=cv["contract_id"] or None,
                    contract_version=cv["contract_version"],
                )
                is_current = ver is None or int(ver) == int(cv["current_version"])
                state = graph_runner.canvas_state(cid, uid) if is_current else None
                cv["validation"] = val
                cv["state"] = state
                return self._json(200, {"canvas": cv, "validation": val, "state": state})
            sub = parts[1]
            if sub == "versions" and len(parts) == 2:
                return self._json(200, {"versions": canvas.versions(cid, uid)})
            if sub == "events" and len(parts) == 2:
                return self._json(200, {"events": canvas.list_events(cid, uid)})
            if sub == "runs" and len(parts) == 2:
                return self._json(200, {"runs": graph_runner.list_runs(cid, uid)})
            if sub == "runs" and len(parts) == 3:
                return self._json(200, graph_runner.get_run(cid, parts[2], uid))
            if sub == "plan" and len(parts) == 2:
                scope = (path_query(self.path).get("scope") or ["dirty"])[0]
                return self._json(200, {"plan": graph_runner.plan_run(cid, uid, scope=scope)})
            if sub == "diff" and len(parts) == 2:
                q = path_query(self.path)
                fv = _opt_int((q.get("from") or [""])[0])
                tv = _opt_int((q.get("to") or [""])[0])
                if fv is None or tv is None:
                    return self._json(400, {"error": "from 与 to 必填"})
                return self._json(200, {"diff": canvas.diff_versions(cid, uid, fv, tv)})
        except canvas.CanvasNotFound:
            return self._json(404, {"error": "not found"})
        except canvas.CanvasError as e:
            return self._json(400, {"error": str(e)})
        return self._json(404, {"error": "not found"})

    def _canvas_create(self, body: dict, uid: int) -> None:
        title = str(body.get("title") or "").strip()
        try:
            if body.get("template"):
                values = body.get("values") if isinstance(body.get("values"), dict) else {}
                cv = canvas.create_from_template(
                    str(body.get("template")),
                    values,
                    owner_id=uid,
                    title=title or None,
                    version=_opt_int(body.get("template_version")),
                    contract_id=str(body.get("contract_id") or ""),
                    note=str(body.get("note") or ""),
                    require_valid=bool(body.get("require_valid", True)),
                )
            else:
                cv = canvas.new_canvas(
                    uid,
                    title or "未命名画布",
                    body.get("graph") if body.get("graph") is not None else None,
                    contract_id=str(body.get("contract_id") or ""),
                    note=str(body.get("note") or ""),
                    created_by=uid,
                )
        except canvas.CanvasError as e:
            return self._json(400, {"error": str(e)})
        val = cv.pop("validation", None) or canvas.validate_graph(
            cv["graph"],
            owner_id=uid or None,
            contract=cv["contract_id"] or None,
            contract_version=cv["contract_version"],
        )
        state = graph_runner.canvas_state(cv["id"], uid)
        cv["validation"] = val
        cv["state"] = state
        return self._json(201, {"canvas": cv, "validation": val, "state": state})

    def _canvas_post(self, path: str, body: dict, uid: int, user: dict) -> None:
        rest = path[len("/api/canvases/"):].strip("/")
        parts = rest.split("/")
        cid = parts[0]
        sub = parts[1] if len(parts) > 1 else ""
        try:
            if sub == "apply" and len(parts) == 2:
                res = canvas.apply_ops(
                    cid,
                    uid,
                    body.get("base_version"),
                    body.get("ops"),
                    note=str(body.get("note") or ""),
                    source=str(body.get("source") or "human"),
                    created_by=uid,
                    title=body.get("title") if "title" in body else None,
                )
                res["validation"] = res.pop("validation", None) or {}
                res["state"] = graph_runner.canvas_state(cid, uid)
                return self._json(200, res)
            if sub == "validate" and len(parts) == 2:
                val = canvas.canvas_validation(
                    cid,
                    owner_id=uid,
                    version=_opt_int(body.get("version")),
                    contract=body.get("contract") or None,
                )
                return self._json(200, {"validation": val})
            if sub == "run" and len(parts) == 2:
                force = body.get("force", False)
                if not isinstance(force, (bool, list)):
                    force = False
                res = graph_runner.start_run(
                    cid,
                    uid,
                    scope=str(body.get("scope") or "dirty"),
                    node_ids=body.get("node_ids") if isinstance(body.get("node_ids"), list) else None,
                    force=force,
                    force_nodes=body.get("force_nodes") if isinstance(body.get("force_nodes"), list) else None,
                    workers=_opt_int(body.get("workers")),
                    budget_tokens=_opt_int(body.get("budget_tokens")),
                    max_calls=_opt_int(body.get("max_calls")),
                    version=_opt_int(body.get("version")),
                    created_by=uid,
                    background=True,
                )
                return self._json(202, {"accepted": True, "run": res["run"], "plan": res["plan"]})
            if sub == "rollback" and len(parts) == 2:
                target = _opt_int(body.get("version"))
                if target is None:
                    return self._json(400, {"error": "version 必填"})
                res = canvas.rollback(cid, uid, target, note=str(body.get("note") or ""))
                res["validation"] = res.pop("validation", None) or {}
                res["state"] = graph_runner.canvas_state(cid, uid)
                return self._json(200, res)
            if sub == "label" and len(parts) == 2:
                ver = _opt_int(body.get("version"))
                if ver is None:
                    return self._json(400, {"error": "version 必填"})
                canvas.label_version(cid, uid, ver, str(body.get("label") or ""))
                return self._json(200, {"ok": True})
            if sub == "to-template" and len(parts) == 2:
                name = str(body.get("name") or "").strip()
                if not name:
                    return self._json(400, {"error": "模板名称必填"})
                tpl = canvas.save_canvas_as_template(
                    cid,
                    uid,
                    name,
                    kind=str(body.get("kind") or "full"),
                    description=str(body.get("description") or ""),
                    promote=body.get("promote") if isinstance(body.get("promote"), list) else None,
                    note=str(body.get("note") or ""),
                    created_by=uid,
                )
                return self._json(200, {"template": tpl})
            if sub == "delete" and len(parts) == 2:
                canvas.delete_canvas(cid, uid)
                return self._json(200, {"deleted": True})
        except canvas.CanvasNotFound:
            return self._json(404, {"error": "not found"})
        except canvas.VersionConflict as e:
            return self._json(409, {"error": str(e), "code": "version_conflict"})
        except graph_runner.MissingKeyError as e:
            return self._json(400, {"error": str(e), "need_key": True, "missing": e.missing})
        except graph_runner.CanvasValidationError as e:
            return self._json(400, {"error": str(e), "validation": e.validation})
        except canvas.CanvasError as e:
            return self._json(400, {"error": str(e)})
        return self._json(404, {"error": "not found"})

    # ---------- 采集与数据分发 ----------

    def _feed_pull(self) -> None:
        tok = self._bearer_token()
        if tok:
            row = tokens.verify_token(tok)
            if not row:
                return self._json(401, {"error": "令牌无效或已吊销"})
            if not tokens.has_scope(row, "feed:pull"):
                return self._json(403, {"error": "令牌缺少权限: feed:pull"})
        else:
            user = self._user()
            if not user:
                return self._json(401, {"error": "未登录", "login": True})
        q = path_query(self.path)
        dataset = (q.get("dataset") or [""])[0].strip() or None
        cursor = _opt_int((q.get("cursor") or ["0"])[0]) or 0
        limit = _opt_int((q.get("limit") or ["100"])[0]) or 100
        try:
            res = feed.pull_records(dataset=dataset, cursor=cursor, limit=limit)
        except feed.FeedError as e:
            return self._json(400, {"error": str(e)})
        return self._json(200, res, self._cors_headers() if tok else None)

    def _bridge_status(self) -> None:
        row = self._bridge_token_row()
        if not row:
            return self._json(401, {"error": "缺少或无效的桥接令牌"}, self._cors_headers())
        uid = int(row["user_id"])
        return self._json(
            200,
            {
                "ok": True,
                "name": row.get("name") or "",
                "pending": len(collect.list_bridge_tasks(uid, status="pending", limit=200)),
                "leased": len(collect.list_bridge_tasks(uid, status="leased", limit=200)),
                "server_time": int(time.time()),
            },
            self._cors_headers(),
        )

    def _bridge_next(self) -> None:
        row = self._bridge_token_row()
        if not row:
            return self._json(401, {"error": "缺少或无效的桥接令牌"}, self._cors_headers())
        q = path_query(self.path)
        try:
            wait = float((q.get("wait") or ["0"])[0] or 0)
        except ValueError:
            wait = 0.0
        task = collect.next_bridge_task(int(row["user_id"]), wait)
        return self._json(200, {"task": task}, self._cors_headers())

    def _bridge_result(self) -> None:
        row = self._bridge_token_row()
        if not row:
            return self._json(401, {"error": "缺少或无效的桥接令牌"}, self._cors_headers())
        body = self._read_json_body()
        if body is None:
            return self._json(400, {"error": "bad json"}, self._cors_headers())
        task_id = str(body.get("task_id") or "").strip()
        if not task_id:
            return self._json(400, {"error": "task_id 必填"}, self._cors_headers())
        task = collect.get_bridge_task(task_id)
        if not task or int(task.get("owner_id") or 0) != int(row["user_id"]):
            return self._json(404, {"error": "not found"}, self._cors_headers())
        result = body.get("result")
        try:
            done = collect.complete_bridge_task(
                task_id,
                bool(body.get("ok", True)),
                result if isinstance(result, dict) else {},
                str(body.get("error") or ""),
            )
        except collect.CollectError as e:
            return self._json(400, {"error": str(e)}, self._cors_headers())
        return self._json(
            200,
            {"ok": True, "task": {"id": done["id"], "status": done["status"], "error": done.get("error") or ""}},
            self._cors_headers(),
        )

    def _feed_ingest(self, body: dict, uid: int, node: str = "") -> None:
        try:
            report = feed.ingest_envelope(body, user_id=uid, node=node)
        except feed.FeedError as e:
            return self._json(400, {"error": str(e)})
        return self._json(200, report)

    def _collect_get(self, path: str, uid: int) -> None:
        q = path_query(self.path)
        rest = path[len("/api/collect/"):].strip("/")
        parts = rest.split("/")
        try:
            if rest == "collectors":
                return self._json(200, {"collectors": collect.list_collectors(uid)})
            if parts[0] == "collectors" and len(parts) == 2:
                col = collect.get_collector(parts[1], owner_id=uid)
                if not col:
                    return self._json(404, {"error": "not found"})
                return self._json(200, {"collector": col})
            if rest == "runs":
                cid = (q.get("collector_id") or [""])[0].strip() or None
                limit = _opt_int((q.get("limit") or ["50"])[0]) or 50
                return self._json(200, {"runs": collect.list_runs(collector_id=cid, owner_id=uid, limit=limit)})
            if parts[0] == "runs" and len(parts) == 2:
                run = collect.get_run(parts[1], owner_id=uid)
                if not run:
                    return self._json(404, {"error": "not found"})
                return self._json(200, {"run": run})
            if rest == "schedules":
                return self._json(200, {"schedules": collect.list_schedules(uid)})
            if parts[0] == "bridge" and len(parts) >= 2 and parts[1] == "tasks":
                if len(parts) == 2:
                    status = (q.get("status") or [""])[0].strip() or None
                    return self._json(200, {"tasks": collect.list_bridge_tasks(uid, status=status)})
                if len(parts) == 3:
                    task = collect.get_bridge_task(parts[2], owner_id=uid)
                    if not task:
                        return self._json(404, {"error": "not found"})
                    return self._json(200, {"task": task})
        except collect.CollectError as e:
            return self._json(400, {"error": str(e)})
        return self._json(404, {"error": "not found"})

    def _collect_post(self, path: str, body: dict, uid: int) -> None:
        rest = path[len("/api/collect/"):].strip("/")
        parts = rest.split("/")
        try:
            if rest == "collectors":
                name = str(body.get("name") or "").strip()
                engine = str(body.get("engine") or "").strip()
                spec = body.get("spec")
                if spec is None:
                    spec = {}
                col = collect.save_collector(
                    uid, name, engine, spec, description=str(body.get("description") or "")
                )
                return self._json(200, {"collector": col})
            if parts[0] == "collectors" and len(parts) == 3:
                cid, action = parts[1], parts[2]
                col = collect.get_collector(cid, owner_id=uid)
                if not col:
                    return self._json(404, {"error": "not found"})
                if action == "delete":
                    collect.delete_collector(col["id"], uid)
                    return self._json(200, {"deleted": True})
                if action == "enable" or action == "disable":
                    out = collect.set_collector_enabled(col["id"], uid, action == "enable")
                    return self._json(200, {"collector": out})
                if action == "run":
                    if body.get("wait"):
                        run = collect.run_collector(
                            col["id"], owner_id=uid, wait=True, timeout=_opt_int(body.get("timeout"))
                        )
                        return self._json(200, {"run": run})

                    def _bg() -> None:
                        try:
                            collect.run_collector(col["id"], owner_id=uid)
                        except Exception as e:  # noqa: BLE001
                            print(f"[web] 采集运行失败: {type(e).__name__}: {e}", flush=True)

                    threading.Thread(target=_bg, daemon=True).start()
                    return self._json(202, {"accepted": True})
            if rest == "schedules":
                collector_id = str(body.get("collector_id") or "").strip()
                if not collector_id:
                    return self._json(400, {"error": "collector_id 必填"})
                trigger = body.get("trigger")
                if trigger is None:
                    trigger = {}
                    if body.get("every") is not None:
                        trigger["every"] = body.get("every")
                    if body.get("cron") is not None:
                        trigger["cron"] = body.get("cron")
                sch = collect.save_schedule(
                    uid,
                    collector_id,
                    trigger,
                    name=str(body.get("name") or ""),
                    enabled=bool(body.get("enabled", True)),
                )
                return self._json(200, {"schedule": sch})
            if parts[0] == "schedules" and len(parts) == 3:
                sid, action = parts[1], parts[2]
                sch = collect.get_schedule(sid, owner_id=uid)
                if not sch:
                    return self._json(404, {"error": "not found"})
                if action == "delete":
                    collect.delete_schedule(sch["id"], uid)
                    return self._json(200, {"deleted": True})
                if action == "pause":
                    return self._json(200, {"schedule": collect.set_schedule_enabled(sch["id"], uid, False)})
                if action == "resume":
                    return self._json(200, {"schedule": collect.set_schedule_enabled(sch["id"], uid, True)})
                if action == "run":
                    if body.get("wait"):
                        run = collect.run_collector(sch["collector_id"], owner_id=uid, trigger="manual")
                        return self._json(200, {"run": run})

                    def _bg_s() -> None:
                        try:
                            collect.run_collector(sch["collector_id"], owner_id=uid, trigger="schedule",
                                                  schedule_id=sch["id"])
                        except Exception as e:  # noqa: BLE001
                            print(f"[web] 计划运行失败: {type(e).__name__}: {e}", flush=True)

                    threading.Thread(target=_bg_s, daemon=True).start()
                    return self._json(202, {"accepted": True})
            if rest == "tick":
                runs = collect.tick(owner_id=uid)
                return self._json(200, {"runs": runs})
            if rest == "browser/ops":
                steps = body.get("steps")
                task = collect.run_browser_ops(
                    uid,
                    steps,
                    wait=bool(body.get("wait", False)),
                    timeout=float(body.get("timeout") or 30),
                )
                return self._json(200, {"task": task})
        except collect.CollectError as e:
            return self._json(400, {"error": str(e)})
        except (TypeError, ValueError) as e:
            return self._json(400, {"error": str(e)})
        return self._json(404, {"error": "not found"})

    def _feed_get(self, path: str, uid: int) -> None:
        q = path_query(self.path)
        if path == "/api/feed/datasets":
            return self._json(200, {"datasets": feed.list_datasets()})
        if path == "/api/feed/records":
            dataset = (q.get("dataset") or [""])[0].strip() or None
            limit = _opt_int((q.get("limit") or ["100"])[0]) or 100
            return self._json(200, {"records": feed.list_records(dataset=dataset, limit=limit)})
        if path == "/api/feed/batches":
            dataset = (q.get("dataset") or [""])[0].strip() or None
            limit = _opt_int((q.get("limit") or ["50"])[0]) or 50
            return self._json(200, {"batches": feed.list_batches(dataset=dataset, limit=limit)})
        if path == "/api/feed/subscriptions":
            return self._json(200, {"subscriptions": feed.list_subscriptions(uid)})
        if path == "/api/feed/deliveries":
            limit = _opt_int((q.get("limit") or ["100"])[0]) or 100
            return self._json(200, {"deliveries": feed.list_deliveries(uid, limit=limit)})
        return self._json(404, {"error": "not found"})

    def _feed_post(self, path: str, body: dict, uid: int) -> None:
        try:
            if path == "/api/feed/ingest":
                return self._feed_ingest(body, uid, node="session")
            if path == "/api/feed/subscriptions":
                sub = feed.add_subscription(
                    uid,
                    str(body.get("name") or ""),
                    str(body.get("target_url") or ""),
                    dataset=str(body.get("dataset") or "*"),
                    token=str(body.get("token") or ""),
                    enabled=bool(body.get("enabled", True)),
                )
                return self._json(200, {"subscription": sub})
            if path.startswith("/api/feed/subscriptions/") and path.endswith("/delete"):
                sid = path[len("/api/feed/subscriptions/"):-len("/delete")].strip("/")
                if not feed.delete_subscription(sid, uid):
                    return self._json(404, {"error": "not found"})
                return self._json(200, {"deleted": True})
            if path.startswith("/api/feed/subscriptions/") and path.endswith("/toggle"):
                sid = path[len("/api/feed/subscriptions/"):-len("/toggle")].strip("/")
                sub = feed.set_subscription_enabled(sid, uid, bool(body.get("enabled", True)))
                if not sub:
                    return self._json(404, {"error": "not found"})
                return self._json(200, {"subscription": sub})
            if path == "/api/feed/deliver":
                return self._json(200, feed.deliver_pending())
        except feed.FeedError as e:
            return self._json(400, {"error": str(e)})
        return self._json(404, {"error": "not found"})

    # ---------- 登录 / 账号 ----------

    def _handle_login(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if not isinstance(body, dict):
                raise ValueError("body")
        except Exception:
            return self._json(400, {"error": "bad json"})
        ip = self._client_ip()
        wait = _login_wait(ip)
        if wait:
            return self._json(
                429, {"error": f"登录失败次数过多，请 {wait} 秒后再试"}, {"Retry-After": str(wait)}
            )
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        if not username or not password:
            return self._json(400, {"error": "请输入用户名和密码"})
        u = auth.authenticate(username, password)
        if not u:
            _login_fail(ip)
            return self._json(401, {"error": "用户名或密码错误"})
        _login_ok(ip)
        token, ttl = auth.create_session(int(u["id"]), ip)
        return self._json(200, {"user": u}, {"Set-Cookie": self._cookie_header(token, ttl)})

    # ---------- POST ----------

    def do_POST(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/api/auth/login":
            return self._handle_login()

        # 扩展桥：令牌鉴权（X-Omni-Bridge-Token 或 Bearer），不走 Cookie/CSRF
        if path == "/api/collect/bridge/next":
            return self._bridge_next()
        if path == "/api/collect/bridge/result":
            return self._bridge_result()
        # 数据推送：带 Bearer 时走令牌鉴权；否则落回登录会话 + CSRF 校验
        if path == "/api/feed/ingest":
            tok_raw = self._bearer_token()
            if tok_raw:
                row = tokens.verify_token(tok_raw)
                if not row:
                    return self._json(401, {"error": "令牌无效或已吊销"})
                if not tokens.has_scope(row, "feed:ingest"):
                    return self._json(403, {"error": "令牌缺少权限: feed:ingest"})
                body = self._read_json_body()
                if body is None:
                    return self._json(400, {"error": "bad json"})
                return self._feed_ingest(body, int(row["user_id"]), node=f"token:{row.get('name') or ''}")

        if path == "/api/intel/ingest" and self._bearer_token():
            row = tokens.verify_token(self._bearer_token())
            if not row:
                return self._json(401, {"error": "令牌无效或已吊销"})
            if not tokens.has_scope(row, "feed:ingest"):
                return self._json(403, {"error": "令牌缺少权限: feed:ingest"})
            raw_len = int(self.headers.get("Content-Length") or 0)
            if raw_len > 16 * 1024 * 1024:
                return self._json(413, {"error": "请求体过大"})
            try:
                payload = json.loads(self.rfile.read(raw_len).decode("utf-8") or "[]")
            except Exception:
                return self._json(400, {"error": "bad json"})
            try:
                rep = intel.ingest_payload(payload, default_source=f"推送 · {row.get('name') or 'token'}")
                return self._json(200, rep)
            except intel.IntelError as e:
                return self._json(400, {"error": str(e)})

        user = self._user()
        if path == "/api/auth/logout":
            token = self._session_token()
            if token:
                auth.delete_session(token)
            return self._json(200, {"ok": True}, {"Set-Cookie": self._cookie_header("", 0)})
        if not user:
            return self._json(401, {"error": "未登录", "login": True})
        if (self.headers.get(CSRF_HEADER) or "").strip().lower() != CSRF_VALUE:
            return self._json(403, {"error": "缺少请求校验头"})
        uid = int(user["id"])

        if path == "/api/workspace/upload":
            return self._workspace_upload()

        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if not isinstance(body, dict):
                raise ValueError("body must be object")
        except Exception:
            return self._json(400, {"error": "bad json"})

        # ---- AI 情报库管理 ----
        if path == "/api/intel/ingest":
            try:
                return self._json(200, intel.ingest_payload(body))
            except intel.IntelError as e:
                return self._json(400, {"error": str(e)})
        if path == "/api/intel/digest/run":
            date_str = str(body.get("date") or "").strip()
            sync_flag = bool(body.get("sync", True))
            use_llm = body.get("use_llm") if isinstance(body.get("use_llm"), bool) else None
            if body.get("wait"):
                try:
                    d = intel.generate_digest(date_str, sync=sync_flag, triggered_by="api", use_llm=use_llm)
                    return self._json(200, {"ok": True, "digest": d})
                except intel.IntelError as e:
                    return self._json(409 if "正在运行" in str(e) else 400, {"error": str(e)})
            return self._json(200, intel.run_digest_async(sync=sync_flag, use_llm=use_llm, date_str=date_str))
        if path == "/api/intel/sync":
            ids = body.get("source_ids") if isinstance(body.get("source_ids"), list) else None
            if ids or body.get("wait"):
                return self._json(200, intel.sync_sources(ids, timeout=18))
            return self._json(200, intel.sync_sources_async(ids))
        if path == "/api/intel/sources":
            if body.get("action") == "delete":
                ok_del = intel.delete_source(str(body.get("id") or ""))
                return self._json(200 if ok_del else 404, {"deleted": ok_del})
            try:
                return self._json(200, intel.save_source(body))
            except intel.IntelError as e:
                return self._json(400, {"error": str(e)})
        if path == "/api/intel/items/update":
            item_id = str(body.get("id") or "")
            try:
                item = intel.update_item(item_id, body) if item_id else None
            except intel.IntelError as e:
                return self._json(400, {"error": str(e)})
            return self._json(200, {"ok": True, "item": item}) if item else self._json(404, {"error": "not found"})
        if path == "/api/intel/items/delete":
            ok = intel.delete_item(str(body.get("id") or ""))
            return self._json(200 if ok else 404, {"ok": ok})

        # ---- 采集、分发与令牌 ----
        if path == "/api/collect" or path.startswith("/api/collect/"):
            return self._collect_post(path, body, uid)
        if path.startswith("/api/feed/"):
            return self._feed_post(path, body, uid)
        if path == "/api/tokens":
            try:
                tok = tokens.add_token(str(body.get("name") or ""), body.get("scopes") or "", uid)
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            return self._json(200, {"token": tok})
        if path == "/api/tokens/revoke":
            ref = str(body.get("id") or body.get("name") or "").strip()
            if not tokens.revoke_token(ref, uid):
                return self._json(404, {"error": "not found"})
            return self._json(200, {"revoked": True})

        # ---- 账号与 Key 配置 ----
        if path == "/api/auth/password":
            old = str(body.get("old_password") or "")
            new = str(body.get("new_password") or "")
            if not auth.verify_user_password(uid, old):
                return self._json(400, {"error": "原密码错误"})
            try:
                auth.set_password(uid, new)
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            auth.delete_user_sessions(uid, keep_token=self._session_token())
            return self._json(200, {"ok": True})

        if path == "/api/keys":
            provider = str(body.get("provider") or "").strip()
            key = str(body.get("key") or body.get("api_key") or "")
            label = str(body.get("label") or "")
            try:
                k = auth.add_api_key(uid, provider, key, label)
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            return self._json(200, {"key": k})

        if path == "/api/keys/delete":
            if not auth.delete_api_key(uid, str(body.get("id") or "")):
                return self._json(404, {"error": "not found"})
            return self._json(200, {"deleted": True})

        if path == "/api/keys/default":
            if not auth.set_default_api_key(uid, str(body.get("id") or "")):
                return self._json(404, {"error": "not found"})
            return self._json(200, {"ok": True})

        if path == "/api/users":
            if not user.get("is_admin"):
                return self._json(403, {"error": "需要管理员权限"})
            username = str(body.get("username") or "").strip()
            password = str(body.get("password") or "")
            try:
                u = auth.create_user(username, password, is_admin=bool(body.get("is_admin")))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            return self._json(200, {"user": u})

        if path == "/api/users/delete":
            if not user.get("is_admin"):
                return self._json(403, {"error": "需要管理员权限"})
            try:
                target_id = int(body.get("id"))
            except (TypeError, ValueError):
                return self._json(400, {"error": "id invalid"})
            if target_id == uid:
                return self._json(400, {"error": "不能删除当前登录账号"})
            target = auth.get_user(target_id)
            if not target:
                return self._json(404, {"error": "not found"})
            if target.get("is_admin") and auth.count_admins() <= 1:
                return self._json(400, {"error": "至少保留一个管理员"})
            auth.delete_user(target_id)
            return self._json(200, {"deleted": True})

        if path == "/api/users/password":
            if not user.get("is_admin"):
                return self._json(403, {"error": "需要管理员权限"})
            try:
                target_id = int(body.get("id"))
                password = str(body.get("password") or "")
            except (TypeError, ValueError):
                return self._json(400, {"error": "id invalid"})
            if not auth.get_user(target_id):
                return self._json(404, {"error": "not found"})
            try:
                auth.set_password(target_id, password)
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            auth.delete_user_sessions(target_id)
            return self._json(200, {"ok": True})

        # ---- 能力库 / 模式（团队共享） ----
        if path == "/api/patterns":
            store.init_db()
            name = str(body.get("name") or "").strip()
            summary = str(body.get("summary") or "").strip()
            text = str(body.get("body") or "").strip()[:20000]
            try:
                p = store.save_pattern(name, text, summary=summary, source="user")
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            return self._json(200, {"pattern": p})

        if path == "/api/caps":
            store.init_db()
            kind = str(body.get("kind") or "").strip().lower()
            name = str(body.get("name") or "").strip()
            summary = str(body.get("summary") or "").strip()
            spec = body.get("spec")
            if isinstance(spec, str):
                try:
                    spec = json.loads(spec or "{}")
                except Exception:
                    return self._json(400, {"error": "spec 不是合法 JSON"})
            if spec is None:
                spec = {}
            text = str(body.get("body") or "")[:20000]
            try:
                cap = capabilities.save_capability(
                    kind, name, summary=summary, spec=spec, body=text, source="user"
                )
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            return self._json(200, {"capability": cap})

        if path == "/api/caps/delete":
            store.init_db()
            try:
                ok = capabilities.delete_capability(str(body.get("kind") or ""), str(body.get("name") or ""))
            except Exception as e:
                return self._json(400, {"error": str(e)})
            if not ok:
                return self._json(404, {"error": "not found"})
            return self._json(200, {"deleted": True})

        if path == "/api/import":
            store.init_db()
            data = body.get("data")
            if data is None:
                return self._json(400, {"error": "data empty"})
            text = json.dumps(data, ensure_ascii=False) if not isinstance(data, str) else data
            try:
                report = capabilities.import_text(
                    text, on_conflict=str(body.get("on_conflict") or "skip"), source="import"
                )
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            return self._json(200, {"report": report})

        if path == "/api/evolve":
            store.init_db()
            try:
                rec = evolve.propose(
                    str(body.get("kind") or ""),
                    str(body.get("request") or ""),
                    name=str(body.get("name") or ""),
                    user_id=uid,
                )
            except cfg.ConfigError as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:
                return self._json(500, {"error": f"{type(e).__name__}: {e}"})
            return self._json(200, {"evolution": rec})

        if path.startswith("/api/evolutions/") and path.count("/") == 4:
            parts = path.strip("/").split("/")
            evo_id, action = parts[2], parts[3]
            if action not in ("approve", "reject", "rollback"):
                return self._json(404, {"error": "not found"})
            store.init_db()
            if not evolve.get_evolution(evo_id):
                return self._json(404, {"error": "not found"})
            try:
                if action == "approve":
                    rec = evolve.approve(evo_id)
                elif action == "reject":
                    rec = evolve.reject(evo_id, str(body.get("reason") or ""))
                else:
                    rec = evolve.rollback(evo_id)
            except cfg.ConfigError as e:
                return self._json(400, {"error": str(e)})
            return self._json(200, {"evolution": rec})

        # ---- 工作目录（团队共享） ----
        if path == "/api/workspace/mkdir":
            try:
                res = workspace.mkdir(str(body.get("path") or ""))
            except workspace.WorkspaceError as e:
                return self._json(400, {"error": str(e)})
            return self._json(200, {"dir": res})
        if path == "/api/workspace/delete":
            try:
                res = workspace.delete(str(body.get("path") or ""))
            except workspace.WorkspaceError as e:
                return self._json(400, {"error": str(e)})
            return self._json(200, {"deleted": res})

        # ---- 组件调用 ----
        if path == "/api/call":
            store.init_db()
            name = str(body.get("name") or "").strip()
            cargs = body.get("args") or {}
            if not name or not isinstance(cargs, dict):
                return self._json(400, {"error": "name 与 args 对象必填"})
            cap = capabilities.get_capability("component", name)
            if not cap:
                return self._json(404, {"error": f"组件不存在: {name}"})
            try:
                result = invoke.invoke_component(cap, cargs, user_id=uid)
            except invoke.InvokeError as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:
                return self._json(500, {"error": f"{type(e).__name__}: {e}"})
            return self._json(200, {"result": result})

        # ---- 画布与模板 ----
        if path == "/api/canvases":
            return self._canvas_create(body, uid)
        if path.startswith("/api/canvases/"):
            return self._canvas_post(path, body, uid, user)
        if path.startswith("/api/templates/") and path.endswith("/publish"):
            if not user.get("is_admin"):
                return self._json(403, {"error": "需要管理员权限"})
            tid = path[len("/api/templates/"):-len("/publish")].strip("/")
            if not tid or "/" in tid:
                return self._json(404, {"error": "not found"})
            try:
                tpl = canvas.publish_template(tid, actor_id=uid, note=str(body.get("note") or ""))
            except canvas.CanvasError as e:
                return self._json(400, {"error": str(e)})
            return self._json(200, {"template": tpl})

        # ---- 任务 ----
        if path == "/api/run":
            requirement = (body.get("requirement") or "").strip()
            dial = body.get("dial") or "standard"
            dispatch = (body.get("dispatch") or "auto").strip().lower()
            if dispatch not in ("auto", "single", "swarm"):
                return self._json(400, {"error": "dispatch invalid"})
            budget = body.get("budget_tokens")
            if budget in ("", None):
                budget = None
            else:
                try:
                    budget = int(budget)
                except (TypeError, ValueError):
                    return self._json(400, {"error": "budget invalid"})
                if budget <= 0:
                    return self._json(400, {"error": "budget invalid"})
            agents = body.get("agents")
            if agents in ("", None):
                agents = None
            else:
                try:
                    agents = int(agents)
                except (TypeError, ValueError):
                    return self._json(400, {"error": "agents invalid"})
                if agents <= 0:
                    return self._json(400, {"error": "agents invalid"})
            pattern = str(body.get("pattern") or "").strip()
            if pattern:
                store.init_db()
                if not store.get_pattern(pattern):
                    return self._json(400, {"error": "pattern invalid"})
            if not requirement:
                return self._json(400, {"error": "requirement empty"})
            try:
                needed = {s.provider for s in cfg.load_registry(user_id=uid).tiers.values()}
            except cfg.ConfigError as e:
                return self._json(400, {"error": str(e)})
            counts = auth.key_counts(uid)
            missing = sorted(p for p in needed if counts.get(p, 0) <= 0)
            if missing:
                return self._json(
                    400,
                    {
                        "error": f"尚未配置 API Key（{', '.join(missing)}），请先到「配置」页添加",
                        "need_key": True,
                    },
                )

            def _background() -> None:
                try:
                    orchestrator.run(
                        requirement, dial, budget_tokens=budget, dispatch=dispatch,
                        pattern=pattern or None, agents=agents, user_id=uid,
                    )
                except Exception as e:
                    print(f"[web] 任务失败: {type(e).__name__}: {e}")

            threading.Thread(target=_background, daemon=True).start()
            return self._json(202, {"accepted": True})

        if path.startswith("/api/tasks/") and path.endswith("/resume"):
            parts = path.strip("/").split("/")
            if len(parts) != 4:
                return self._json(404, {"error": "not found"})
            task_id = parts[2]
            answer = str(body.get("answer") or "").strip()[:2000]
            if not answer:
                return self._json(400, {"error": "answer empty"})
            t = store.get_task(task_id)
            if not t or int(t.get("user_id") or 0) != uid:
                return self._json(404, {"error": "not found"})
            if t["status"] != "waiting":
                return self._json(409, {"error": "task not waiting"})

            def _resume() -> None:
                try:
                    orchestrator.resume(task_id, answer, user_id=uid)
                except Exception as e:
                    print(f"[web] 恢复失败: {type(e).__name__}: {e}")

            threading.Thread(target=_resume, daemon=True).start()
            return self._json(202, {"accepted": True})

        if path.startswith("/api/tasks/") and path.endswith("/continue"):
            parts = path.strip("/").split("/")
            if len(parts) != 4:
                return self._json(404, {"error": "not found"})
            task_id = parts[2]
            text = str(body.get("text") or body.get("message") or body.get("answer") or "").strip()[:2000]
            if not text:
                return self._json(400, {"error": "text empty"})
            t = store.get_task(task_id)
            if not t or int(t.get("user_id") or 0) != uid:
                return self._json(404, {"error": "not found"})
            if t["status"] != "done":
                return self._json(409, {"error": "task not done"})

            def _continue() -> None:
                try:
                    orchestrator.continue_task(task_id, text, user_id=uid)
                except Exception as e:
                    print(f"[web] 继续失败: {type(e).__name__}: {e}")

            threading.Thread(target=_continue, daemon=True).start()
            return self._json(202, {"accepted": True})

        return self._json(404, {"error": "not found"})


class _Server(ThreadingHTTPServer):
    """Windows 下用独占绑定，禁止第二个进程复用同一端口。"""

    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def serve(host: str = "127.0.0.1", port: int = 8765) -> None:
    store.init_db()
    intel.ensure_schema()
    intel.start_daily_scheduler()
    if collect.scheduler_enabled():
        collect.start_scheduler_thread()
    httpd = _Server((host, port), Handler)
    print(f"http://{host}:{port}", flush=True)
    if host == "127.0.0.1":
        try:
            class _V6Server(_Server):
                address_family = socket.AF_INET6

            v6 = _V6Server(("::1", port), Handler)
            threading.Thread(target=v6.serve_forever, daemon=True).start()
            print(f"http://[::1]:{port}", flush=True)
        except OSError as e:
            print(f"[web] IPv6 回环绑定失败: {e}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        httpd.shutdown()
