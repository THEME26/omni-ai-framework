"""网站采集脚手架：采集器定义、三种引擎（aiohttp / playwright / 浏览器扩展桥）、运行记录与定时调度。

- aiohttp / playwright 为可选依赖，运行期惰性导入；未安装时抛 EngineUnavailable 并给出安装提示。
- extension 引擎不直接启动浏览器，而是把任务排进桥接队列（collect_bridge_tasks），
  由 Chrome / Edge 扩展（extension/omni-collector）用令牌轮询领取、在真实标签页中执行并回传 HTML / 结果。
- 调度：`every`（秒或 10m / 2h / 1d）或标准 5 段 cron；`tick()` 处理到期计划。
  Web 服务启动时按环境变量 `OMNI_SCHEDULER`（默认 on；off/0/false/no 关闭）起后台线程周期 tick。
- 采集结果统一经 feed.ingest_envelope 入库并按订阅分发。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import Any

from omni import feed, scrape, store

ENGINES = ("aiohttp", "playwright", "extension")
_ACTION_OPS = ("open", "wait", "wait_ms", "click", "fill", "press", "scroll", "extract")
_NAME_RE = re.compile(r"^[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9._\-\u4e00-\u9fff ]{0,59}$")
_URL_RE = re.compile(r"^https?://[^\s]+$", re.I)


class CollectError(ValueError):
    """采集配置 / 运行期错误。"""


class EngineUnavailable(CollectError):
    """引擎依赖（aiohttp / playwright / 浏览器）不可用。"""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


# ============================ 存储 ============================

_SCHEMA = """
CREATE TABLE IF NOT EXISTS collect_collectors (
  id TEXT PRIMARY KEY,
  owner_id INTEGER NOT NULL DEFAULT 0,
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  engine TEXT NOT NULL,
  spec TEXT NOT NULL DEFAULT '{}',
  enabled INTEGER NOT NULL DEFAULT 1,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(owner_id, name)
);

CREATE TABLE IF NOT EXISTS collect_schedules (
  id TEXT PRIMARY KEY,
  owner_id INTEGER NOT NULL DEFAULT 0,
  collector_id TEXT NOT NULL,
  name TEXT NOT NULL DEFAULT '',
  trigger TEXT NOT NULL DEFAULT '{}',
  enabled INTEGER NOT NULL DEFAULT 1,
  next_run_at REAL,
  last_run_at REAL,
  last_run_id TEXT,
  last_status TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS collect_runs (
  id TEXT PRIMARY KEY,
  collector_id TEXT NOT NULL,
  schedule_id TEXT,
  owner_id INTEGER NOT NULL DEFAULT 0,
  engine TEXT NOT NULL DEFAULT '',
  trigger TEXT NOT NULL DEFAULT 'manual',
  status TEXT NOT NULL DEFAULT 'running',
  fetched INTEGER NOT NULL DEFAULT 0,
  records INTEGER NOT NULL DEFAULT 0,
  accepted INTEGER NOT NULL DEFAULT 0,
  duplicates INTEGER NOT NULL DEFAULT 0,
  rejected INTEGER NOT NULL DEFAULT 0,
  error TEXT NOT NULL DEFAULT '',
  stats TEXT NOT NULL DEFAULT '{}',
  bridge_task_id TEXT,
  created_at TEXT NOT NULL,
  finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_collect_runs_collector ON collect_runs(collector_id, created_at);

CREATE TABLE IF NOT EXISTS collect_bridge_tasks (
  id TEXT PRIMARY KEY,
  owner_id INTEGER NOT NULL DEFAULT 0,
  run_id TEXT,
  kind TEXT NOT NULL DEFAULT 'collect',
  payload TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'pending',
  lease_until REAL,
  result TEXT NOT NULL DEFAULT '',
  error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_collect_bridge_status ON collect_bridge_tasks(status, owner_id);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)


# ============================ 配置校验 ============================


def _num(v: Any, field: str, lo: float, hi: float) -> float:
    if isinstance(v, bool) or v is None or v == "":
        raise CollectError(f"{field} 须为数字")
    try:
        n = float(v)
    except (TypeError, ValueError):
        raise CollectError(f"{field} 须为数字")
    if n < lo or n > hi:
        raise CollectError(f"{field} 须在 {lo}–{hi} 之间")
    return n


def _check_url(u: Any, field: str = "url") -> str:
    if not isinstance(u, str) or not _URL_RE.match(u.strip()):
        raise CollectError(f"{field} 须为合法的 http(s) 地址")
    return u.strip()


def _normalize_actions(raw: Any) -> list[dict]:
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise CollectError("actions / steps 须为数组")
    out: list[dict] = []
    for i, a in enumerate(raw):
        if not isinstance(a, dict):
            raise CollectError(f"动作 #{i} 须为对象")
        op = str(a.get("op") or "").strip().lower()
        if op not in _ACTION_OPS:
            raise CollectError(f"动作 #{i} 的 op 不支持: {op or '(空)'}（可选：{', '.join(_ACTION_OPS)}）")
        item: dict[str, Any] = {"op": op}
        if op == "open":
            item["url"] = _check_url(a.get("url"), f"动作 #{i}.url")
        elif op == "wait":
            sel = str(a.get("selector") or "").strip()
            if not sel:
                raise CollectError(f"动作 #{i} 缺少 selector")
            item["selector"] = sel
            if a.get("timeout_ms") not in (None, ""):
                item["timeout_ms"] = int(_num(a["timeout_ms"], f"动作 #{i}.timeout_ms", 100, 300000))
        elif op == "wait_ms":
            item["ms"] = int(_num(a.get("ms", 500), f"动作 #{i}.ms", 0, 120000))
        elif op in ("click", "press", "fill"):
            sel = str(a.get("selector") or "").strip()
            if not sel:
                raise CollectError(f"动作 #{i} 缺少 selector")
            item["selector"] = sel
            if op == "fill":
                item["value"] = str(a.get("value") if a.get("value") is not None else "")
            if op == "press":
                key = str(a.get("key") or "").strip()
                if not key:
                    raise CollectError(f"动作 #{i} 缺少 key")
                item["key"] = key
        elif op == "scroll":
            to = str(a.get("to") or "bottom").strip()
            item["to"] = to
            if to not in ("bottom", "top") and not to.startswith("#") and not to.startswith("."):
                item["selector"] = to
                item["to"] = "selector"
        elif op == "extract":
            item["selector"] = str(a.get("selector") or "body").strip()
            item["attr"] = str(a.get("attr") or "text").strip()
        out.append(item)
    if len(out) > 100:
        raise CollectError("动作过多（上限 100 步）")
    return out


def normalize_collector(engine: str, spec: Any, *, name: str = "") -> tuple[str, dict]:
    """校验并规范化采集器定义。返回 (engine, spec)。"""
    engine = (engine or "").strip().lower()
    if engine not in ENGINES:
        raise CollectError(f"engine 不支持: {engine or '(空)'}（可选：{', '.join(ENGINES)}）")
    if not isinstance(spec, dict):
        raise CollectError("spec 须为对象")

    urls: list[str] = []
    if spec.get("urls") is not None:
        if not isinstance(spec["urls"], list) or not all(isinstance(u, str) for u in spec["urls"]):
            raise CollectError("urls 须为字符串数组")
        urls.extend(u.strip() for u in spec["urls"] if u.strip())
    if spec.get("url"):
        urls.insert(0, str(spec["url"]).strip())
    if not urls:
        raise CollectError("缺少 url / urls")
    if len(urls) > 200:
        raise CollectError("urls 过多（上限 200）")
    urls = [_check_url(u, "url") for u in dict.fromkeys(urls)]

    dataset = str(spec.get("dataset") or "").strip()
    if not dataset:
        base = re.sub(r"[^A-Za-z0-9._-]+", "-", name or "").strip("-._").lower()[:64]
        dataset = base if base and feed.DATASET_RE.match(base) else "default"
    if not feed.DATASET_RE.match(dataset):
        raise CollectError("dataset 非法：需匹配 [A-Za-z0-9][A-Za-z0-9._-]{0,63}")

    req = spec.get("request") or {}
    if not isinstance(req, dict):
        raise CollectError("request 须为对象")
    method = str(req.get("method") or "GET").strip().upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
        raise CollectError(f"request.method 不支持: {method}")
    headers = req.get("headers") or {}
    if not isinstance(headers, dict) or not all(
        isinstance(k, str) and isinstance(v, (str, int, float)) and not isinstance(v, bool)
        for k, v in headers.items()
    ):
        raise CollectError("request.headers 须为字符串键值对象")
    params = req.get("params") or {}
    if not isinstance(params, dict):
        raise CollectError("request.params 须为对象")

    try:
        extract = scrape.validate_extract(spec.get("extract"))
    except scrape.ScrapeError as e:
        raise CollectError(f"extract 非法: {e}") from e

    b = spec.get("browser") or {}
    if not isinstance(b, dict):
        raise CollectError("browser 须为对象")
    wait_until = str(b.get("wait_until") or "domcontentloaded").strip().lower()
    if wait_until not in ("load", "domcontentloaded", "networkidle", "commit"):
        raise CollectError("browser.wait_until 仅支持 load / domcontentloaded / networkidle / commit")
    channel = str(b.get("channel") or "").strip().lower()
    if channel not in ("", "chrome", "msedge", "chromium"):
        raise CollectError("browser.channel 仅支持 空 / chrome / msedge / chromium")
    vp = b.get("viewport") or {}
    if not isinstance(vp, dict):
        raise CollectError("browser.viewport 须为对象")
    viewport = {
        "width": int(_num(vp.get("width", 1280), "browser.viewport.width", 320, 3840)),
        "height": int(_num(vp.get("height", 800), "browser.viewport.height", 240, 2160)),
    }
    actions = _normalize_actions(b.get("actions") if b.get("actions") is not None else spec.get("actions"))

    browser = {
        "headless": bool(b.get("headless", True)),
        "channel": channel,
        "executable_path": str(b.get("executable_path") or "").strip(),
        "wait_until": wait_until,
        "wait_selector": str(b.get("wait_selector") or "").strip(),
        "wait_ms": int(_num(b.get("wait_ms", 0), "browser.wait_ms", 0, 120000)),
        "scroll": int(_num(b.get("scroll", 0), "browser.scroll", 0, 100)),
        "timeout_ms": int(_num(b.get("timeout_ms", 30000), "browser.timeout_ms", 1000, 300000)),
        "user_agent": str(b.get("user_agent") or "").strip(),
        "viewport": viewport,
        "actions": actions,
    }

    out: dict[str, Any] = {
        "urls": urls,
        "dataset": dataset,
        "request": {
            "method": method,
            "headers": {str(k): str(v) for k, v in headers.items()},
            "params": {str(k): str(v) for k, v in params.items()},
            "body": req.get("body"),
            "timeout": _num(req.get("timeout", 20), "request.timeout", 1, 300),
            "max_bytes": int(_num(req.get("max_bytes", 2_000_000), "request.max_bytes", 1024, 50_000_000)),
            "concurrency": int(_num(req.get("concurrency", 4), "request.concurrency", 1, 16)),
        },
        "extract": extract,
        "browser": browser,
        "dispatch": bool(spec.get("dispatch", True)),
        "wait_seconds": int(_num(spec.get("wait_seconds", 60), "wait_seconds", 1, 600)),
    }
    return engine, out


# ============================ 采集器 CRUD ============================


def _collector_row(row: sqlite3.Row | dict) -> dict:
    d = dict(row)
    try:
        d["spec"] = json.loads(d.get("spec") or "{}")
    except (TypeError, ValueError):
        d["spec"] = {}
    d["enabled"] = bool(d.get("enabled"))
    return d


def save_collector(owner_id: int, name: str, engine: str, spec: Any, description: str = "") -> dict:
    name = (name or "").strip()
    if not name or not _NAME_RE.match(name):
        raise CollectError("采集器名称非法：允许中英文、数字、点、下划线、连字符与空格，最长 60")
    engine, norm = normalize_collector(engine, spec, name=name)
    now = _now()
    with store._db() as conn:
        row = conn.execute(
            "SELECT * FROM collect_collectors WHERE owner_id=? AND name=? COLLATE NOCASE",
            (int(owner_id or 0), name),
        ).fetchone()
        if row:
            cid = row["id"]
            conn.execute(
                "UPDATE collect_collectors SET engine=?, description=?, spec=?, version=version+1, updated_at=? WHERE id=?",
                (engine, description or "", json.dumps(norm, ensure_ascii=False), now, cid),
            )
        else:
            cid = _new_id("col")
            conn.execute(
                "INSERT INTO collect_collectors(id,owner_id,name,description,engine,spec,enabled,version,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,1,1,?,?)",
                (cid, int(owner_id or 0), name, description or "", engine, json.dumps(norm, ensure_ascii=False), now, now),
            )
    return get_collector(cid)  # type: ignore[return-value]


def get_collector(ref: str, owner_id: int | None = None) -> dict | None:
    ref = (ref or "").strip()
    if not ref:
        return None
    with store._db() as conn:
        if owner_id is None:
            row = conn.execute(
                "SELECT * FROM collect_collectors WHERE id=? OR name=? COLLATE NOCASE ORDER BY created_at LIMIT 1",
                (ref, ref),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM collect_collectors WHERE (id=? OR name=? COLLATE NOCASE) AND owner_id=?"
                " ORDER BY created_at LIMIT 1",
                (ref, ref, int(owner_id)),
            ).fetchone()
    return _collector_row(row) if row else None


def list_collectors(owner_id: int | None = None) -> list[dict]:
    with store._db() as conn:
        if owner_id is None:
            rows = conn.execute("SELECT * FROM collect_collectors ORDER BY created_at DESC, id").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM collect_collectors WHERE owner_id=? ORDER BY created_at DESC, id",
                (int(owner_id),),
            ).fetchall()
    return [_collector_row(r) for r in rows]


def set_collector_enabled(ref: str, owner_id: int | None, enabled: bool) -> dict | None:
    col = get_collector(ref, owner_id=owner_id)
    if not col:
        return None
    with store._db() as conn:
        conn.execute(
            "UPDATE collect_collectors SET enabled=?, updated_at=? WHERE id=?",
            (1 if enabled else 0, _now(), col["id"]),
        )
    return get_collector(col["id"])


def delete_collector(ref: str, owner_id: int | None = None) -> bool:
    col = get_collector(ref, owner_id=owner_id)
    if not col:
        return False
    with store._db() as conn:
        conn.execute("DELETE FROM collect_collectors WHERE id=?", (col["id"],))
        conn.execute("DELETE FROM collect_schedules WHERE collector_id=?", (col["id"],))
    return True


# ============================ 运行记录 ============================


def _run_row(row: sqlite3.Row | dict) -> dict:
    d = dict(row)
    try:
        d["stats"] = json.loads(d.get("stats") or "{}")
    except (TypeError, ValueError):
        d["stats"] = {}
    return d


def get_run(run_id: str, owner_id: int | None = None) -> dict | None:
    with store._db() as conn:
        if owner_id is None:
            row = conn.execute("SELECT * FROM collect_runs WHERE id=?", (run_id,)).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM collect_runs WHERE id=? AND owner_id=?", (run_id, int(owner_id))
            ).fetchone()
    return _run_row(row) if row else None


def list_runs(
    collector_id: str | None = None,
    owner_id: int | None = None,
    limit: int = 50,
) -> list[dict]:
    limit = max(1, min(500, int(limit or 50)))
    sql = "SELECT * FROM collect_runs WHERE 1=1"
    args: list[Any] = []
    if collector_id:
        sql += " AND collector_id=?"
        args.append(collector_id)
    if owner_id is not None:
        sql += " AND owner_id=?"
        args.append(int(owner_id))
    sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
    args.append(limit)
    with store._db() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [_run_row(r) for r in rows]


def _finish_run(run_id: str, status: str, *, error: str = "", stats: dict | None = None,
                fetched: int = 0, records: int = 0, accepted: int = 0, duplicates: int = 0,
                rejected: int = 0) -> None:
    with store._db() as conn:
        conn.execute(
            "UPDATE collect_runs SET status=?, fetched=?, records=?, accepted=?, duplicates=?, rejected=?,"
            " error=?, stats=?, finished_at=? WHERE id=?",
            (
                status, fetched, records, accepted, duplicates, rejected,
                (error or "")[:4000], json.dumps(stats or {}, ensure_ascii=False), _now(), run_id,
            ),
        )


def _finalize_pages(run_id: str, col: dict, pages: list[dict], errors: list[str] | None = None) -> dict:
    """把抓取到的页面做字段抽取 → 写入 feed → 更新运行记录。"""
    spec = col["spec"]
    errs = list(errors or [])
    records: list[dict] = []
    page_stats: list[dict] = []
    fetched = 0
    for pg in pages:
        url = pg.get("url") or ""
        if pg.get("error"):
            errs.append(f"{url}: {pg['error']}")
            page_stats.append({"url": url, "error": pg["error"]})
            continue
        fetched += 1
        try:
            recs = scrape.extract_records(
                pg.get("text") or "", spec["extract"], base_url=pg.get("final_url") or url
            )
        except Exception as e:
            errs.append(f"{url}: 抽取失败 {type(e).__name__}: {e}")
            page_stats.append({"url": url, "status": pg.get("status"), "error": f"抽取失败: {e}"})
            continue
        records.extend(recs)
        page_stats.append(
            {
                "url": url,
                "final_url": pg.get("final_url") or url,
                "status": pg.get("status"),
                "chars": len(pg.get("text") or ""),
                "records": len(recs),
            }
        )

    report: dict = {}
    if records:
        try:
            report = feed.ingest_envelope(
                {"schema": feed.FEED_SCHEMA, "dataset": spec["dataset"], "source": col["id"], "records": records},
                user_id=int(col["owner_id"]),
                dispatch=bool(spec.get("dispatch", True)),
                run_id=run_id,
            )
        except Exception as e:
            errs.append(f"入库失败: {type(e).__name__}: {e}")

    rejected_list = report.get("rejected") or []
    rejected = len(rejected_list) if isinstance(rejected_list, list) else int(report.get("rejected") or 0)
    if fetched == 0 and errs:
        status = "failed"
    elif errs or rejected:
        status = "partial"
    else:
        status = "done"
    stats = {
        "pages": page_stats,
        "errors": errs[:20],
        "batch_id": report.get("batch_id") or "",
        "deliveries": report.get("deliveries") or 0,
    }
    if rejected_list:
        stats["rejected"] = rejected_list[:20]
    _finish_run(
        run_id,
        status,
        error="; ".join(errs)[:4000],
        stats=stats,
        fetched=fetched,
        records=len(records),
        accepted=int(report.get("accepted") or 0),
        duplicates=int(report.get("duplicates") or 0),
        rejected=rejected,
    )
    return get_run(run_id)  # type: ignore[return-value]


def _fail_run(run_id: str, error: str) -> None:
    with store._db() as conn:
        row = conn.execute("SELECT status FROM collect_runs WHERE id=?", (run_id,)).fetchone()
    if not row or row["status"] in ("done", "partial", "failed"):
        return
    _finish_run(run_id, "failed", error=error, stats={"errors": [error[:500]]})


def _extension_payload(col: dict) -> dict:
    spec = col["spec"]
    b = spec["browser"]
    return {
        "kind": "collect",
        "collector_id": col["id"],
        "urls": spec["urls"],
        "browser": {
            "wait_selector": b["wait_selector"],
            "wait_ms": b["wait_ms"],
            "scroll": b["scroll"],
            "timeout_ms": b["timeout_ms"],
            "actions": b["actions"],
        },
    }


def run_collector(
    ref: str,
    owner_id: int | None = None,
    *,
    trigger: str = "manual",
    schedule_id: str | None = None,
    wait: bool = False,
    timeout: float | None = None,
) -> dict:
    """执行一次采集。aiohttp / playwright 同步跑完；extension 入桥接队列，wait=True 时等待回传。"""
    col = get_collector(ref, owner_id=owner_id)
    if not col:
        raise CollectError(f"采集器不存在: {ref}")
    if not col["enabled"]:
        raise CollectError(f"采集器已停用: {col['name']}")
    owner = int(col["owner_id"])
    run_id = _new_id("run")
    now = _now()
    with store._db() as conn:
        conn.execute(
            "INSERT INTO collect_runs(id,collector_id,schedule_id,owner_id,engine,trigger,status,created_at)"
            " VALUES(?,?,?,?,?,?,'running',?)",
            (run_id, col["id"], schedule_id, owner, col["engine"], trigger, now),
        )

    spec = col["spec"]
    if col["engine"] == "extension":
        task_id = enqueue_bridge_task(owner, kind="collect", payload=_extension_payload(col), run_id=run_id)
        with store._db() as conn:
            conn.execute(
                "UPDATE collect_runs SET status='waiting_browser', bridge_task_id=? WHERE id=?",
                (task_id, run_id),
            )
        if wait:
            deadline = time.time() + float(timeout if timeout is not None else (spec.get("wait_seconds") or 60))
            while time.time() < deadline:
                r = get_run(run_id)
                if r and r["status"] not in ("running", "waiting_browser"):
                    break
                time.sleep(0.25)
        return get_run(run_id)  # type: ignore[return-value]

    try:
        pages = _fetch_pages(col["engine"], spec)
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        _finish_run(run_id, "failed", error=err, stats={"errors": [err[:500]]})
        return get_run(run_id)  # type: ignore[return-value]
    return _finalize_pages(run_id, col, pages)


# ============================ 三种引擎 ============================


def _run_async(coro):
    """在同步调用栈里跑协程；若当前线程已有事件循环则换到独立线程执行。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    out: dict[str, Any] = {}

    def _thread() -> None:
        try:
            out["value"] = asyncio.run(coro)
        except BaseException as e:  # noqa: BLE001
            out["error"] = e

    t = threading.Thread(target=_thread, name="omni-collect-async")
    t.start()
    t.join()
    if "error" in out:
        raise out["error"]
    return out.get("value")


def _decode_bytes(data: bytes, charset: str = "") -> str:
    candidates: list[str] = []
    if charset:
        candidates.append(charset)
    head = data[:2048].decode("ascii", "ignore").lower()
    m = re.search(r'charset=["\']?([a-z0-9_\-]+)', head)
    if m:
        candidates.append(m.group(1))
    candidates += ["utf-8", "gb18030", "latin-1"]
    for enc in candidates:
        try:
            return data.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", "replace")


def fetch_aiohttp(urls: list[str], request: dict | None = None) -> list[dict]:
    """用 aiohttp 并发抓取一组 URL；单 URL 失败只记在该条结果的 error 里。"""
    try:
        import aiohttp  # type: ignore
    except Exception as e:  # pragma: no cover - 取决于环境
        raise EngineUnavailable("未安装 aiohttp：请执行 pip install aiohttp") from e

    req = request or {}
    method = str(req.get("method") or "GET").upper()
    headers = {str(k): str(v) for k, v in (req.get("headers") or {}).items()}
    headers.setdefault("User-Agent", "omni-collect/1.0 (aiohttp)")
    params = req.get("params") or None
    body = req.get("body")
    timeout = float(req.get("timeout") or 20)
    max_bytes = int(req.get("max_bytes") or 2_000_000)
    concurrency = max(1, int(req.get("concurrency") or 4))

    async def one(session, sem, url: str) -> dict:
        async with sem:
            try:
                kwargs: dict[str, Any] = {"headers": headers, "timeout": aiohttp.ClientTimeout(total=timeout)}
                if params:
                    kwargs["params"] = params
                if body is not None:
                    if isinstance(body, (dict, list)):
                        kwargs["json"] = body
                    else:
                        kwargs["data"] = str(body)
                async with session.request(method, url, **kwargs) as resp:
                    raw = await resp.content.read(max_bytes + 1)
                    truncated = len(raw) > max_bytes
                    text = _decode_bytes(raw[:max_bytes], resp.charset or "")
                    return {
                        "url": url,
                        "final_url": str(resp.url),
                        "status": resp.status,
                        "content_type": resp.headers.get("Content-Type", ""),
                        "text": text,
                        "bytes": len(raw[:max_bytes]),
                        "truncated": truncated,
                    }
            except Exception as e:  # noqa: BLE001
                return {"url": url, "error": f"{type(e).__name__}: {e}"}

    async def run_all() -> list[dict]:
        sem = asyncio.Semaphore(concurrency)
        async with aiohttp.ClientSession() as session:
            return list(await asyncio.gather(*(one(session, sem, u) for u in urls)))

    return _run_async(run_all())


def fetch_playwright(urls: list[str], browser: dict | None = None) -> list[dict]:
    """用 Playwright 启动 Chromium（可指定 channel=chrome/msedge 或 executable_path）逐页渲染后取 HTML。"""
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except Exception as e:  # pragma: no cover - 取决于环境
        raise EngineUnavailable(
            "未安装 playwright：请执行 pip install playwright && python -m playwright install chromium"
        ) from e

    opts = browser or {}
    timeout_ms = int(opts.get("timeout_ms") or 30000)
    out: list[dict] = []
    try:
        with sync_playwright() as p:
            launch_kwargs: dict[str, Any] = {"headless": bool(opts.get("headless", True))}
            if opts.get("channel"):
                launch_kwargs["channel"] = str(opts["channel"])
            if opts.get("executable_path"):
                launch_kwargs["executable_path"] = str(opts["executable_path"])
            try:
                browser_obj = p.chromium.launch(**launch_kwargs)
            except Exception as e:  # noqa: BLE001
                raise EngineUnavailable(
                    f"启动浏览器失败（可执行 python -m playwright install chromium）: {type(e).__name__}: {e}"
                ) from e
            try:
                for url in urls:
                    ctx_kwargs: dict[str, Any] = {}
                    vp = opts.get("viewport") or {}
                    if vp.get("width") and vp.get("height"):
                        ctx_kwargs["viewport"] = {"width": int(vp["width"]), "height": int(vp["height"])}
                    if opts.get("user_agent"):
                        ctx_kwargs["user_agent"] = str(opts["user_agent"])
                    context = browser_obj.new_context(**ctx_kwargs)
                    page = context.new_page()
                    try:
                        resp = page.goto(
                            url,
                            wait_until=str(opts.get("wait_until") or "domcontentloaded"),
                            timeout=timeout_ms,
                        )
                        if opts.get("wait_selector"):
                            page.wait_for_selector(str(opts["wait_selector"]), timeout=timeout_ms)
                        if opts.get("wait_ms"):
                            page.wait_for_timeout(int(opts["wait_ms"]))
                        for _ in range(int(opts.get("scroll") or 0)):
                            page.evaluate("window.scrollTo(0, document.body ? document.body.scrollHeight : 0)")
                            page.wait_for_timeout(500)
                        html = page.content()
                        out.append(
                            {
                                "url": url,
                                "final_url": page.url,
                                "status": resp.status if resp else 0,
                                "content_type": "text/html",
                                "text": html,
                                "bytes": len(html.encode("utf-8")),
                                "title": page.title(),
                            }
                        )
                    except Exception as e:  # noqa: BLE001
                        out.append({"url": url, "error": f"{type(e).__name__}: {e}"})
                    finally:
                        context.close()
            finally:
                browser_obj.close()
    except EngineUnavailable:
        raise
    except Exception as e:  # noqa: BLE001
        raise EngineUnavailable(f"Playwright 运行失败: {type(e).__name__}: {e}") from e
    return out


def _fetch_pages(engine: str, spec: dict) -> list[dict]:
    if engine == "aiohttp":
        return fetch_aiohttp(spec["urls"], spec["request"])
    if engine == "playwright":
        return fetch_playwright(spec["urls"], spec["browser"])
    raise CollectError(f"不支持的引擎: {engine}")


# ============================ 浏览器扩展桥 ============================


def _bridge_row(row: sqlite3.Row | dict, *, with_result: bool = True) -> dict:
    d = dict(row)
    try:
        d["payload"] = json.loads(d.get("payload") or "{}")
    except (TypeError, ValueError):
        d["payload"] = {}
    if with_result:
        raw = d.get("result") or ""
        try:
            d["result"] = json.loads(raw) if raw else None
        except (TypeError, ValueError):
            d["result"] = raw
    else:
        d.pop("result", None)
    return d


def enqueue_bridge_task(
    owner_id: int, *, kind: str = "collect", payload: dict | None = None, run_id: str | None = None
) -> str:
    if kind not in ("collect", "ops"):
        raise CollectError(f"桥接任务类型不支持: {kind}")
    tid = _new_id("br")
    now = _now()
    with store._db() as conn:
        conn.execute(
            "INSERT INTO collect_bridge_tasks(id,owner_id,run_id,kind,payload,status,created_at,updated_at)"
            " VALUES(?,?,?,?,?,'pending',?,?)",
            (tid, int(owner_id or 0), run_id, kind, json.dumps(payload or {}, ensure_ascii=False), now, now),
        )
    return tid


def get_bridge_task(task_id: str, owner_id: int | None = None) -> dict | None:
    with store._db() as conn:
        if owner_id is None:
            row = conn.execute("SELECT * FROM collect_bridge_tasks WHERE id=?", (task_id,)).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM collect_bridge_tasks WHERE id=? AND owner_id=?",
                (task_id, int(owner_id)),
            ).fetchone()
    return _bridge_row(row) if row else None


def list_bridge_tasks(
    owner_id: int | None = None, status: str | None = None, limit: int = 50
) -> list[dict]:
    limit = max(1, min(200, int(limit or 50)))
    sql = "SELECT * FROM collect_bridge_tasks WHERE 1=1"
    args: list[Any] = []
    if owner_id is not None:
        sql += " AND owner_id=?"
        args.append(int(owner_id))
    if status:
        sql += " AND status=?"
        args.append(status)
    sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
    args.append(limit)
    with store._db() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [_bridge_row(r, with_result=False) for r in rows]


def next_bridge_task(owner_id: int, wait_seconds: float = 0) -> dict | None:
    """扩展领取下一个待办任务：置为 leased（120 秒租约，过期自动回到 pending）。wait_seconds>0 时长轮询。"""
    try:
        wait = max(0.0, min(25.0, float(wait_seconds or 0)))
    except (TypeError, ValueError):
        wait = 0.0
    deadline = time.time() + wait
    while True:
        now = time.time()
        with store._db() as conn:
            conn.execute(
                "UPDATE collect_bridge_tasks SET status='pending', lease_until=NULL, updated_at=?"
                " WHERE status='leased' AND lease_until IS NOT NULL AND lease_until < ?",
                (_now(), now),
            )
            row = conn.execute(
                "SELECT * FROM collect_bridge_tasks WHERE owner_id=? AND status='pending'"
                " ORDER BY created_at, id LIMIT 1",
                (int(owner_id),),
            ).fetchone()
            if row:
                conn.execute(
                    "UPDATE collect_bridge_tasks SET status='leased', lease_until=?, updated_at=? WHERE id=?",
                    (now + 120, _now(), row["id"]),
                )
                d = dict(row)
                d["status"] = "leased"
                d["lease_until"] = now + 120
                return _bridge_row(d)
        if time.time() >= deadline:
            return None
        time.sleep(0.35)


def complete_bridge_task(
    task_id: str, ok: bool, result: dict | None = None, error: str = ""
) -> dict:
    """扩展回传执行结果：collect 任务继续走字段抽取 → feed 入库；ops 任务仅落结果。"""
    task = get_bridge_task(task_id)
    if not task:
        raise CollectError(f"桥接任务不存在: {task_id}")
    if task["status"] == "done":
        return task
    now = _now()
    if not ok:
        msg = (error or "浏览器扩展执行失败")[:4000]
        with store._db() as conn:
            conn.execute(
                "UPDATE collect_bridge_tasks SET status='failed', error=?, updated_at=? WHERE id=?",
                (msg, now, task_id),
            )
        if task.get("run_id"):
            _fail_run(task["run_id"], msg)
        return get_bridge_task(task_id)  # type: ignore[return-value]

    res = result if isinstance(result, dict) else {}
    with store._db() as conn:
        conn.execute(
            "UPDATE collect_bridge_tasks SET status='done', result=?, error='', updated_at=? WHERE id=?",
            (json.dumps(res, ensure_ascii=False), now, task_id),
        )
    if task["kind"] == "collect" and task.get("run_id"):
        payload = task.get("payload") or {}
        col = get_collector(payload.get("collector_id") or "")
        if not col:
            _fail_run(task["run_id"], "采集器已删除")
        else:
            pages: list[dict] = []
            for p in res.get("pages") or []:
                if not isinstance(p, dict):
                    continue
                pages.append(
                    {
                        "url": p.get("url") or p.get("final_url") or "",
                        "final_url": p.get("final_url") or p.get("url") or "",
                        "status": p.get("status") or 0,
                        "title": p.get("title") or "",
                        "text": p.get("html") or "",
                    }
                )
            if not pages and res.get("html"):
                pages.append(
                    {
                        "url": res.get("url") or "",
                        "final_url": res.get("final_url") or res.get("url") or "",
                        "status": res.get("status") or 0,
                        "text": res.get("html") or "",
                    }
                )
            _finalize_pages(task["run_id"], col, pages, list(res.get("errors") or []))
    return get_bridge_task(task_id)  # type: ignore[return-value]


def run_browser_ops(owner_id: int, steps: Any, *, wait: bool = False, timeout: float = 30) -> dict:
    """通过扩展在真实浏览器里执行一串操作（open/wait/click/fill/press/scroll/extract）。"""
    norm = _normalize_actions(steps)
    if not norm:
        raise CollectError("steps 不能为空")
    task_id = enqueue_bridge_task(owner_id, kind="ops", payload={"steps": norm})
    if wait:
        deadline = time.time() + float(timeout)
        while time.time() < deadline:
            t = get_bridge_task(task_id)
            if t and t["status"] in ("done", "failed"):
                break
            time.sleep(0.25)
    return get_bridge_task(task_id)  # type: ignore[return-value]


# ============================ 定时调度 ============================


def parse_every(v: Any) -> int:
    if isinstance(v, bool):
        raise CollectError("every 须为秒数或 30s / 10m / 2h / 1d")
    if isinstance(v, (int, float)):
        sec = int(v)
    else:
        s = str(v).strip().lower()
        m = re.match(r"^(\d+)\s*([smhd]?)$", s)
        if not m:
            raise CollectError("every 格式：秒数或 30s / 10m / 2h / 1d")
        sec = int(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
    if sec < 1:
        raise CollectError("every 至少 1 秒")
    if sec > 366 * 86400:
        raise CollectError("every 不能超过 366 天")
    return sec


_MONTH_NAMES = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
                "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
_DOW_NAMES = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}


def _cron_val(tok: str, names: dict[str, int] | None, lo: int, hi: int) -> int:
    t = tok.strip().lower()
    if names and t in names:
        return names[t]
    try:
        v = int(t)
    except ValueError:
        raise CollectError(f"cron 字段非法: {tok}")
    if v < lo or v > hi:
        raise CollectError(f"cron 字段超出范围 {lo}-{hi}: {tok}")
    return v


def _parse_cron_field(field: str, lo: int, hi: int, names: dict[str, int] | None = None) -> set[int]:
    vals: set[int] = set()
    for part in str(field).strip().lower().split(","):
        part = part.strip()
        if not part:
            raise CollectError("cron 字段不能为空")
        step = 1
        base = part
        if "/" in part:
            base, step_s = part.split("/", 1)
            try:
                step = int(step_s)
            except ValueError:
                raise CollectError(f"cron 步长非法: {part}")
            if step <= 0:
                raise CollectError(f"cron 步长须为正整数: {part}")
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a, b = base.split("-", 1)
            start, end = _cron_val(a, names, lo, hi), _cron_val(b, names, lo, hi)
            if start > end:
                raise CollectError(f"cron 范围起点大于终点: {part}")
        else:
            start = _cron_val(base, names, lo, hi)
            end = hi if "/" in part else start
        vals.update(range(start, end + 1, step))
    if not vals:
        raise CollectError(f"cron 字段无匹配值: {field}")
    return vals


def _cron_sets(expr: str) -> dict:
    fields = str(expr).split()
    if len(fields) != 5:
        raise CollectError("cron 须为 5 段：分 时 日 月 周（如 0 */2 * * *）")
    minute = _parse_cron_field(fields[0], 0, 59)
    hour = _parse_cron_field(fields[1], 0, 23)
    dom = _parse_cron_field(fields[2], 1, 31)
    month = _parse_cron_field(fields[3], 1, 12, _MONTH_NAMES)
    dow = _parse_cron_field(fields[4], 0, 7, _DOW_NAMES)
    if 7 in dow:
        dow.discard(7)
        dow.add(0)
    return {
        "minute": minute,
        "hour": hour,
        "dom": dom,
        "month": month,
        "dow": dow,
        "dom_any": fields[2].strip() == "*",
        "dow_any": fields[4].strip() == "*",
    }


def _cron_day_match(sets: dict, dt: datetime) -> bool:
    dom_ok = dt.day in sets["dom"]
    dow_val = (dt.weekday() + 1) % 7  # Python 周一=0 → cron 周日=0
    dow_ok = dow_val in sets["dow"]
    if sets["dom_any"] and sets["dow_any"]:
        return True
    if sets["dom_any"]:
        return dow_ok
    if sets["dow_any"]:
        return dom_ok
    return dom_ok or dow_ok


def next_cron_time(expr: str, after: float) -> float:
    """返回 after 之后（不含 after）最近一次匹配的 unix 时间戳（服务器本地时区）。"""
    sets = _cron_sets(expr)
    dt = (datetime.fromtimestamp(after).astimezone() + timedelta(minutes=1)).replace(second=0, microsecond=0)
    end = dt + timedelta(days=366 * 2)
    while dt < end:
        if dt.month not in sets["month"]:
            ny = dt.year + (1 if dt.month == 12 else 0)
            nm = 1 if dt.month == 12 else dt.month + 1
            dt = dt.replace(year=ny, month=nm, day=1, hour=0, minute=0)
            continue
        if not _cron_day_match(sets, dt):
            dt = (dt + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if dt.hour not in sets["hour"]:
            dt = (dt + timedelta(hours=1)).replace(minute=0)
            continue
        if dt.minute not in sets["minute"]:
            dt = dt + timedelta(minutes=1)
            continue
        return dt.timestamp()
    raise CollectError("cron 表达式在两年内没有匹配时间")


def normalize_trigger(trigger: Any) -> dict:
    if isinstance(trigger, str):
        t = trigger.strip()
        if t.startswith("cron:"):
            trigger = {"cron": t[5:].strip()}
        elif t.startswith("every:"):
            trigger = {"every": t[6:].strip()}
        elif len(t.split()) == 5:
            trigger = {"cron": t}
        else:
            trigger = {"every": t}
    if not isinstance(trigger, dict):
        raise CollectError("trigger 须为对象（{every: ...} 或 {cron: ...}）")
    if trigger.get("cron"):
        expr = " ".join(str(trigger["cron"]).split())
        _cron_sets(expr)  # 只做校验
        return {"cron": expr}
    if trigger.get("every") not in (None, ""):
        return {"every": parse_every(trigger["every"])}
    raise CollectError("trigger 需要 every（如 600 / 10m）或 cron（5 段表达式）")


def next_run_after(trigger: dict, after: float) -> float:
    if "every" in trigger:
        return float(after) + int(trigger["every"])
    return next_cron_time(trigger["cron"], after)


def _schedule_row(row: sqlite3.Row | dict) -> dict:
    d = dict(row)
    try:
        d["trigger"] = json.loads(d.get("trigger") or "{}")
    except (TypeError, ValueError):
        d["trigger"] = {}
    d["enabled"] = bool(d.get("enabled"))
    return d


def save_schedule(
    owner_id: int,
    collector_ref: str,
    trigger: Any,
    name: str = "",
    enabled: bool = True,
    schedule_ref: str | None = None,
) -> dict:
    col = get_collector(collector_ref, owner_id=owner_id)
    if not col:
        raise CollectError(f"采集器不存在: {collector_ref}")
    trig = normalize_trigger(trigger)
    now_ts = time.time()
    now = _now()
    with store._db() as conn:
        if schedule_ref:
            row = conn.execute(
                "SELECT * FROM collect_schedules WHERE (id=? OR name=?) AND owner_id=?",
                (schedule_ref, schedule_ref, int(owner_id or 0)),
            ).fetchone()
            if not row:
                raise CollectError(f"计划不存在: {schedule_ref}")
            sid = row["id"]
            next_at = next_run_after(trig, now_ts) if enabled else None
            conn.execute(
                "UPDATE collect_schedules SET collector_id=?, name=?, trigger=?, enabled=?, next_run_at=?,"
                " updated_at=? WHERE id=?",
                (
                    col["id"], (name or row["name"] or col["name"])[:80],
                    json.dumps(trig, ensure_ascii=False), 1 if enabled else 0, next_at, now, sid,
                ),
            )
        else:
            sid = _new_id("sch")
            next_at = next_run_after(trig, now_ts) if enabled else None
            conn.execute(
                "INSERT INTO collect_schedules(id,owner_id,collector_id,name,trigger,enabled,next_run_at,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    sid, int(owner_id or 0), col["id"], (name or col["name"])[:80],
                    json.dumps(trig, ensure_ascii=False), 1 if enabled else 0, next_at, now, now,
                ),
            )
    return get_schedule(sid)  # type: ignore[return-value]


def get_schedule(ref: str, owner_id: int | None = None) -> dict | None:
    ref = (ref or "").strip()
    if not ref:
        return None
    with store._db() as conn:
        if owner_id is None:
            row = conn.execute(
                "SELECT * FROM collect_schedules WHERE id=? OR name=? ORDER BY created_at LIMIT 1",
                (ref, ref),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM collect_schedules WHERE (id=? OR name=?) AND owner_id=?"
                " ORDER BY created_at LIMIT 1",
                (ref, ref, int(owner_id)),
            ).fetchone()
    return _schedule_row(row) if row else None


def list_schedules(owner_id: int | None = None) -> list[dict]:
    with store._db() as conn:
        if owner_id is None:
            rows = conn.execute(
                "SELECT s.*, c.name AS collector_name, c.engine AS engine"
                " FROM collect_schedules s LEFT JOIN collect_collectors c ON c.id=s.collector_id"
                " ORDER BY s.created_at DESC, s.id"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT s.*, c.name AS collector_name, c.engine AS engine"
                " FROM collect_schedules s LEFT JOIN collect_collectors c ON c.id=s.collector_id"
                " WHERE s.owner_id=? ORDER BY s.created_at DESC, s.id",
                (int(owner_id),),
            ).fetchall()
    return [_schedule_row(r) for r in rows]


def set_schedule_enabled(ref: str, owner_id: int | None, enabled: bool) -> dict | None:
    sch = get_schedule(ref, owner_id=owner_id)
    if not sch:
        return None
    next_at = next_run_after(sch["trigger"], time.time()) if enabled else None
    with store._db() as conn:
        conn.execute(
            "UPDATE collect_schedules SET enabled=?, next_run_at=?, updated_at=? WHERE id=?",
            (1 if enabled else 0, next_at, _now(), sch["id"]),
        )
    return get_schedule(sch["id"])


def delete_schedule(ref: str, owner_id: int | None = None) -> bool:
    sch = get_schedule(ref, owner_id=owner_id)
    if not sch:
        return False
    with store._db() as conn:
        conn.execute("DELETE FROM collect_schedules WHERE id=?", (sch["id"],))
    return True


def tick(owner_id: int | None = None, now: float | None = None) -> list[dict]:
    """执行所有到期的启用计划（到期一次跑一次；下一次按 now 起算，不补跑错过的时段）。"""
    now = time.time() if now is None else float(now)
    sql = "SELECT * FROM collect_schedules WHERE enabled=1 AND next_run_at IS NOT NULL AND next_run_at <= ?"
    args: list[Any] = [now]
    if owner_id is not None:
        sql += " AND owner_id=?"
        args.append(int(owner_id))
    with store._db() as conn:
        due = [_schedule_row(r) for r in conn.execute(sql, args).fetchall()]

    out: list[dict] = []
    for sch in due:
        run_id = None
        status = "failed"
        err = ""
        try:
            run = run_collector(sch["collector_id"], trigger="schedule", schedule_id=sch["id"])
            run_id = run["id"]
            status = run["status"]
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
        try:
            next_at = next_run_after(sch["trigger"], now)
        except Exception:
            next_at = None
        with store._db() as conn:
            conn.execute(
                "UPDATE collect_schedules SET last_run_at=?, last_run_id=?, last_status=?, next_run_at=?, updated_at=?"
                " WHERE id=?",
                (now, run_id, status, next_at, _now(), sch["id"]),
            )
        out.append(
            {"schedule_id": sch["id"], "collector_id": sch["collector_id"], "run_id": run_id,
             "status": status, "next_run_at": next_at, "error": err}
        )
    return out


def scheduler_enabled() -> bool:
    return (os.environ.get("OMNI_SCHEDULER", "on") or "on").strip().lower() not in (
        "off", "0", "false", "no", "disabled",
    )


_scheduler_lock = threading.Lock()
_scheduler_started = False


def start_scheduler_thread(interval: float | None = None) -> bool:
    """启动后台调度线程（每个进程最多一次）：周期 tick 到期计划并重试 feed 待投递项。"""
    global _scheduler_started
    with _scheduler_lock:
        if _scheduler_started:
            return False
        _scheduler_started = True
    try:
        poll = float(interval or os.environ.get("OMNI_SCHEDULER_POLL", "30") or 30)
    except ValueError:
        poll = 30.0
    poll = max(1.0, poll)

    def _loop() -> None:
        while True:
            try:
                tick()
            except Exception as e:  # noqa: BLE001
                print(f"[collect] 调度 tick 失败: {type(e).__name__}: {e}", flush=True)
            try:
                feed.deliver_pending()
            except Exception as e:  # noqa: BLE001
                print(f"[feed] 投递重试失败: {type(e).__name__}: {e}", flush=True)
            time.sleep(poll)

    threading.Thread(target=_loop, name="omni-scheduler", daemon=True).start()
    return True
