"""数据分发：统一信封 `omni.feed.v1` 的校验、入库、拉取、订阅与投递，是 omni 集群化的数据总线。

数据流：
  采集器（aiohttp / playwright / extension）或外部节点 --POST /api/feed/ingest--> feed_records
  feed_records --拉取（GET /api/feed/pull，按 seq 游标）--> 消费节点
  feed_records --订阅（webhook 推送同一信封格式）--> 下游节点 / 服务

信封格式（omni.feed.v1）：
  {
    "schema": "omni.feed.v1",
    "dataset": "news.example",          # 数据集标识（字母数字 . _ -，1-64 位）
    "source": "col_xxx 或节点名",        # 可选
    "batch_id": "可选，幂等批次号",
    "produced_at": "2026-12-31T22:00:00+08:00",
    "records": [
      {"key": "唯一键（缺省取 url 或内容哈希）", "title": "", "url": "", "content": "",
       "summary": "", "published_at": "", "tags": [], "raw": {}}
    ]
  }
  记录里的其它字段原样保留；同一 dataset 内以 key 去重（先写入者为准）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from typing import Any

from omni import auth, store

FEED_SCHEMA = "omni.feed.v1"
DATASET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,63}$")
MAX_ATTEMPTS = 5
_KNOWN_STR_FIELDS = ("key", "title", "url", "content", "summary", "published_at")


class FeedError(ValueError):
    pass


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _max_records() -> int:
    try:
        return max(1, min(5000, int(os.environ.get("OMNI_FEED_MAX_RECORDS", "500"))))
    except ValueError:
        return 500


_SCHEMA = """
CREATE TABLE IF NOT EXISTS feed_batches (
  id TEXT PRIMARY KEY,
  dataset TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT '',
  schema TEXT NOT NULL DEFAULT 'omni.feed.v1',
  node TEXT NOT NULL DEFAULT '',
  user_id INTEGER NOT NULL DEFAULT 0,
  received INTEGER NOT NULL DEFAULT 0,
  accepted INTEGER NOT NULL DEFAULT 0,
  duplicates INTEGER NOT NULL DEFAULT 0,
  rejected INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS feed_records (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT NOT NULL UNIQUE,
  dataset TEXT NOT NULL,
  record_key TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT '',
  run_id TEXT,
  batch_id TEXT,
  hash TEXT NOT NULL,
  payload TEXT NOT NULL,
  user_id INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  UNIQUE(dataset, record_key)
);
CREATE INDEX IF NOT EXISTS idx_feed_records_dataset ON feed_records(dataset, seq);

CREATE TABLE IF NOT EXISTS feed_subscriptions (
  id TEXT PRIMARY KEY,
  owner_id INTEGER NOT NULL DEFAULT 0,
  name TEXT NOT NULL,
  target_url TEXT NOT NULL,
  dataset TEXT NOT NULL DEFAULT '*',
  token_enc TEXT NOT NULL DEFAULT '',
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS feed_deliveries (
  id TEXT PRIMARY KEY,
  subscription_id TEXT NOT NULL,
  batch_id TEXT NOT NULL,
  dataset TEXT NOT NULL,
  payload TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  last_status INTEGER,
  last_error TEXT NOT NULL DEFAULT '',
  next_attempt_at REAL,
  created_at TEXT NOT NULL,
  delivered_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_feed_deliveries_status ON feed_deliveries(status, next_attempt_at);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)


# ---------------- 信封校验 ----------------


def normalize_record(rec: Any) -> dict:
    if not isinstance(rec, dict):
        raise FeedError("records[] 须为对象")
    out: dict[str, Any] = {}
    for k, v in rec.items():
        if not isinstance(k, str) or not k:
            raise FeedError("记录字段名须为非空字符串")
        out[k] = v
    for k in _KNOWN_STR_FIELDS:
        if out.get(k) is None:
            out.pop(k, None)
            continue
        v = out[k]
        if not isinstance(v, (str, int, float)) or isinstance(v, bool):
            raise FeedError(f"字段 {k} 须为字符串")
        s = str(v)
        if k == "content":
            s = s[:500_000]
        out[k] = s
    if "tags" in out and out["tags"] is not None:
        tags = out["tags"]
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.replace("，", ",").split(",") if t.strip()]
        if not isinstance(tags, list) or not all(isinstance(t, (str, int, float)) for t in tags):
            raise FeedError("tags 须为字符串列表")
        out["tags"] = [str(t) for t in tags]
    if "raw" in out and out["raw"] is not None and not isinstance(out["raw"], dict):
        raise FeedError("raw 须为对象")
    key = str(out.get("key") or "").strip()
    if not key:
        if out.get("url"):
            key = str(out["url"]).strip()
        else:
            canon = json.dumps(rec, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            key = hashlib.sha256(canon.encode("utf-8")).hexdigest()[:24]
    out["key"] = key[:512]
    return out


def normalize_envelope(env: Any) -> dict:
    if not isinstance(env, dict):
        raise FeedError("信封须为 JSON 对象")
    schema = str(env.get("schema") or FEED_SCHEMA).strip()
    if schema != FEED_SCHEMA:
        raise FeedError(f"不支持的信封格式: {schema}（当前仅支持 {FEED_SCHEMA}）")
    dataset = str(env.get("dataset") or "").strip()
    if not DATASET_RE.match(dataset):
        raise FeedError("dataset 非法：需匹配 [A-Za-z0-9][A-Za-z0-9._-]{0,63}")
    records_in = env.get("records")
    if not isinstance(records_in, list) or not records_in:
        raise FeedError("records 须为非空数组")
    if len(records_in) > _max_records():
        raise FeedError(f"单批 records 超过上限 {_max_records()}")
    batch_id = str(env.get("batch_id") or "").strip() or ("b_" + uuid.uuid4().hex[:12])
    return {
        "schema": FEED_SCHEMA,
        "dataset": dataset,
        "source": str(env.get("source") or "").strip()[:160],
        "batch_id": batch_id[:120],
        "produced_at": str(env.get("produced_at") or "").strip() or _now(),
        "records": records_in,
    }


def _record_hash(record: dict) -> str:
    canon = json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


# ---------------- 入库 ----------------


def ingest_envelope(
    env: dict,
    *,
    user_id: int = 0,
    node: str = "",
    dispatch: bool = True,
    sync: bool = False,
    run_id: str | None = None,
) -> dict:
    """校验信封、逐条写入（dataset+key 去重）、记录批次，并按订阅创建投递。"""
    norm = normalize_envelope(env)
    dataset = norm["dataset"]
    now = _now()
    accepted_records: list[dict] = []
    rejected: list[dict] = []
    record_ids: list[str] = []
    created_at = now

    with store._db() as conn:
        # batch_id 冲突时另起一个，避免覆盖别人的批次记录
        batch_id = norm["batch_id"]
        if conn.execute("SELECT 1 FROM feed_batches WHERE id=?", (batch_id,)).fetchone():
            batch_id = batch_id[:100] + "_" + uuid.uuid4().hex[:6]
        for idx, raw in enumerate(norm["records"]):
            try:
                rec = normalize_record(raw)
            except FeedError as e:
                rejected.append({"index": idx, "error": str(e)})
                continue
            rid = _new_id("rec")
            h = _record_hash(rec)
            try:
                conn.execute(
                    "INSERT INTO feed_records(id,dataset,record_key,source,run_id,batch_id,hash,payload,user_id,created_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        rid, dataset, rec["key"], norm["source"], run_id, batch_id, h,
                        json.dumps(rec, ensure_ascii=False), int(user_id or 0), now,
                    ),
                )
            except sqlite3.IntegrityError:
                continue
            accepted_records.append(rec)
            record_ids.append(rid)
        received = len(norm["records"])
        duplicates = received - len(rejected) - len(accepted_records)
        conn.execute(
            "INSERT INTO feed_batches(id,dataset,source,schema,node,user_id,received,accepted,duplicates,rejected,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                batch_id, dataset, norm["source"], FEED_SCHEMA, node[:120], int(user_id or 0),
                received, len(accepted_records), duplicates, len(rejected), now,
            ),
        )

    report: dict[str, Any] = {
        "ok": True,
        "schema": FEED_SCHEMA,
        "dataset": dataset,
        "batch_id": batch_id,
        "received": received,
        "accepted": len(accepted_records),
        "duplicates": duplicates,
        "rejected": rejected,
        "record_ids": record_ids,
        "deliveries": 0,
    }
    if dispatch and accepted_records:
        report["deliveries"] = _enqueue_and_dispatch(
            batch_id=batch_id,
            dataset=dataset,
            source=norm["source"],
            records=accepted_records,
            sync=sync,
        )
    if accepted_records:
        try:
            from omni import intel
            mirror_rep = intel.mirror_from_feed(dataset, accepted_records, source=norm["source"])
            if mirror_rep:
                report["intel_mirror"] = {k: mirror_rep.get(k) for k in ("inserted", "updated", "duplicates", "ok") if k in mirror_rep}
        except Exception:  # noqa: BLE001
            pass
    return report


# ---------------- 订阅与投递 ----------------


def _envelope(dataset: str, source: str, batch_id: str, records: list[dict]) -> dict:
    return {
        "schema": FEED_SCHEMA,
        "dataset": dataset,
        "source": source,
        "batch_id": batch_id,
        "produced_at": _now(),
        "records": records,
    }


def _enqueue_and_dispatch(
    *, batch_id: str, dataset: str, source: str, records: list[dict], sync: bool
) -> int:
    payload = json.dumps(_envelope(dataset, source, batch_id, records), ensure_ascii=False)
    now = _now()
    created = 0
    with store._db() as conn:
        subs = conn.execute(
            "SELECT id, dataset FROM feed_subscriptions WHERE enabled=1"
            " AND (dataset='*' OR dataset='' OR dataset=?)",
            (dataset,),
        ).fetchall()
        for s in subs:
            sid = s["id"]
            conn.execute(
                "INSERT INTO feed_deliveries(id,subscription_id,batch_id,dataset,payload,status,attempts,created_at)"
                " VALUES(?,?,?,?,?,'pending',0,?)",
                (_new_id("dlv"), sid, batch_id, dataset, payload, now),
            )
            created += 1
    if created:
        if sync:
            deliver_pending()
        else:
            threading.Thread(target=deliver_pending, name="omni-feed-deliver", daemon=True).start()
    return created


def _msg_text(raw: Any, fallback: str) -> str:
    try:
        text = raw.decode("utf-8", "replace")
    except Exception:
        text = ""
    return (text or fallback)[:400]


def _post_json(url: str, payload: str, token: str = "", timeout: float = 10.0) -> tuple[bool, int, str]:
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "omni-feed/1.0",
        "X-Omni-Feed-Schema": FEED_SCHEMA,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=payload.encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(500)
            code = int(getattr(resp, "status", 200) or 200)
            if 200 <= code < 300:
                return True, code, _msg_text(body, "ok")
            return False, code, _msg_text(body, f"HTTP {code}")
    except urllib.error.HTTPError as e:
        return False, int(e.code), _msg_text(e.read(500) if hasattr(e, "read") else "", str(e))
    except Exception as e:
        return False, 0, f"{type(e).__name__}: {e}"[:400]


def deliver_pending(limit: int = 50, timeout: float = 10.0) -> dict:
    """尝试投递到期的 pending 投递；失败按指数退避重试，超过上限标 failed。"""
    now = time.time()
    attempted = done = failed = 0
    with store._db() as conn:
        rows = conn.execute(
            "SELECT d.id, d.payload, d.attempts, s.target_url, s.token_enc, s.enabled AS sub_enabled"
            " FROM feed_deliveries d JOIN feed_subscriptions s ON s.id=d.subscription_id"
            " WHERE d.status='pending' AND (d.next_attempt_at IS NULL OR d.next_attempt_at <= ?)"
            " ORDER BY d.created_at, d.id LIMIT ?",
            (now, int(limit)),
        ).fetchall()
    for r in rows:
        if not r["sub_enabled"]:
            continue
        attempted += 1
        token = ""
        if r["token_enc"]:
            try:
                token = auth.decrypt_secret(r["token_enc"])
            except Exception:
                token = ""
        ok, code, msg = _post_json(r["target_url"], r["payload"], token, timeout=timeout)
        attempts = int(r["attempts"] or 0) + 1
        with store._db() as conn:
            if ok:
                done += 1
                conn.execute(
                    "UPDATE feed_deliveries SET status='done', attempts=?, last_status=?, last_error='',"
                    " delivered_at=?, next_attempt_at=NULL WHERE id=?",
                    (attempts, code, _now(), r["id"]),
                )
            else:
                final = attempts >= MAX_ATTEMPTS
                if final:
                    failed += 1
                backoff = min(3600.0, 15.0 * (2 ** (attempts - 1)))
                conn.execute(
                    "UPDATE feed_deliveries SET status=?, attempts=?, last_status=?, last_error=?,"
                    " next_attempt_at=? WHERE id=?",
                    (
                        "failed" if final else "pending",
                        attempts, code if code else None, msg,
                        None if final else time.time() + backoff,
                        r["id"],
                    ),
                )
    return {"attempted": attempted, "done": done, "failed": failed}


def _sub_public(row: sqlite3.Row | dict) -> dict:
    d = dict(row)
    d.pop("token_enc", None)
    d["enabled"] = bool(d.get("enabled"))
    d["has_token"] = bool(d.get("_has_token"))
    d.pop("_has_token", None)
    return d


def add_subscription(
    owner_id: int,
    name: str,
    target_url: str,
    dataset: str = "*",
    token: str = "",
    enabled: bool = True,
) -> dict:
    name = (name or "").strip()[:80]
    if not name:
        raise FeedError("订阅名称不能为空")
    target_url = (target_url or "").strip()
    if not re.match(r"^https?://[^\s]+$", target_url, re.I):
        raise FeedError("target_url 须为合法的 http(s) 地址")
    dataset = (dataset or "*").strip()
    if dataset != "*" and not DATASET_RE.match(dataset):
        raise FeedError("dataset 须为 * 或合法数据集名")
    token_enc = auth.encrypt_secret(token) if token else ""
    sid = _new_id("sub")
    now = _now()
    with store._db() as conn:
        conn.execute(
            "INSERT INTO feed_subscriptions(id,owner_id,name,target_url,dataset,token_enc,enabled,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (sid, int(owner_id or 0), name, target_url, dataset, token_enc, 1 if enabled else 0, now, now),
        )
    return get_subscription(sid)


def get_subscription(ref: str, owner_id: int | None = None) -> dict | None:
    ref = (ref or "").strip()
    if not ref:
        return None
    with store._db() as conn:
        if owner_id is None:
            row = conn.execute(
                "SELECT * FROM feed_subscriptions WHERE id=? OR name=? ORDER BY created_at LIMIT 1",
                (ref, ref),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM feed_subscriptions WHERE (id=? OR name=?) AND owner_id=? ORDER BY created_at LIMIT 1",
                (ref, ref, int(owner_id)),
            ).fetchone()
    if not row:
        return None
    d = dict(row)
    d["_has_token"] = bool(d.get("token_enc"))
    return _sub_public(d)


def list_subscriptions(owner_id: int | None = None) -> list[dict]:
    with store._db() as conn:
        if owner_id is None:
            rows = conn.execute("SELECT * FROM feed_subscriptions ORDER BY created_at DESC, id").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM feed_subscriptions WHERE owner_id=? ORDER BY created_at DESC, id",
                (int(owner_id),),
            ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["_has_token"] = bool(d.get("token_enc"))
        out.append(_sub_public(d))
    return out


def set_subscription_enabled(ref: str, owner_id: int | None, enabled: bool) -> dict | None:
    sub = get_subscription(ref, owner_id=owner_id)
    if not sub:
        return None
    with store._db() as conn:
        conn.execute(
            "UPDATE feed_subscriptions SET enabled=?, updated_at=? WHERE id=?",
            (1 if enabled else 0, _now(), sub["id"]),
        )
    return get_subscription(sub["id"])


def delete_subscription(ref: str, owner_id: int | None = None) -> bool:
    sub = get_subscription(ref, owner_id=owner_id)
    if not sub:
        return False
    with store._db() as conn:
        conn.execute("DELETE FROM feed_subscriptions WHERE id=?", (sub["id"],))
    return True


def list_deliveries(owner_id: int | None = None, limit: int = 100) -> list[dict]:
    with store._db() as conn:
        if owner_id is None:
            rows = conn.execute(
                "SELECT d.id,d.subscription_id,s.name AS subscription_name,d.batch_id,d.dataset,d.status,"
                "d.attempts,d.last_status,d.last_error,d.created_at,d.delivered_at"
                " FROM feed_deliveries d LEFT JOIN feed_subscriptions s ON s.id=d.subscription_id"
                " ORDER BY d.created_at DESC, d.id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT d.id,d.subscription_id,s.name AS subscription_name,d.batch_id,d.dataset,d.status,"
                "d.attempts,d.last_status,d.last_error,d.created_at,d.delivered_at"
                " FROM feed_deliveries d JOIN feed_subscriptions s ON s.id=d.subscription_id"
                " WHERE s.owner_id=? ORDER BY d.created_at DESC, d.id DESC LIMIT ?",
                (int(owner_id), int(limit)),
            ).fetchall()
    return [dict(r) for r in rows]


# ---------------- 拉取与查询 ----------------


def _record_public(row: sqlite3.Row) -> dict:
    try:
        payload = json.loads(row["payload"])
    except (TypeError, ValueError):
        payload = {}
    return {
        "seq": int(row["seq"]),
        "id": row["id"],
        "dataset": row["dataset"],
        "source": row["source"],
        "run_id": row["run_id"],
        "batch_id": row["batch_id"],
        "created_at": row["created_at"],
        "record": payload,
    }


def pull_records(dataset: str | None = None, cursor: int = 0, limit: int = 100) -> dict:
    """按 seq 游标增量拉取；返回同一信封格式（records 里额外带 seq）。"""
    if dataset:
        dataset = dataset.strip()
        if dataset != "*" and not DATASET_RE.match(dataset):
            raise FeedError("dataset 非法")
    if dataset == "*":
        dataset = None
    try:
        cursor = max(0, int(cursor or 0))
        limit = max(1, min(1000, int(limit or 100)))
    except (TypeError, ValueError):
        raise FeedError("cursor / limit 须为整数")
    with store._db() as conn:
        if dataset:
            rows = conn.execute(
                "SELECT * FROM feed_records WHERE dataset=? AND seq>? ORDER BY seq ASC LIMIT ?",
                (dataset, cursor, limit + 1),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM feed_records WHERE seq>? ORDER BY seq ASC LIMIT ?",
                (cursor, limit + 1),
            ).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    records: list[dict] = []
    for r in rows:
        item = _record_public(r)
        rec = dict(item["record"])
        rec["seq"] = item["seq"]
        rec["dataset"] = item["dataset"]
        records.append(rec)
    next_cursor = int(rows[-1]["seq"]) if rows else cursor
    return {
        "schema": FEED_SCHEMA,
        "dataset": dataset or "*",
        "cursor": next_cursor,
        "has_more": has_more,
        "count": len(records),
        "records": records,
    }


def list_datasets() -> list[dict]:
    with store._db() as conn:
        rows = conn.execute(
            "SELECT dataset, COUNT(*) AS count, COALESCE(MAX(seq),0) AS last_seq,"
            " MIN(created_at) AS first_at, MAX(created_at) AS updated_at"
            " FROM feed_records GROUP BY dataset ORDER BY dataset"
        ).fetchall()
    return [dict(r) for r in rows]


def list_records(dataset: str | None = None, limit: int = 100) -> list[dict]:
    try:
        limit = max(1, min(1000, int(limit or 100)))
    except (TypeError, ValueError):
        limit = 100
    with store._db() as conn:
        if dataset:
            rows = conn.execute(
                "SELECT * FROM feed_records WHERE dataset=? ORDER BY seq DESC LIMIT ?",
                (dataset, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM feed_records ORDER BY seq DESC LIMIT ?", (limit,)
            ).fetchall()
    return [_record_public(r) for r in rows]


def list_batches(dataset: str | None = None, limit: int = 50) -> list[dict]:
    limit = max(1, min(500, int(limit or 50)))
    with store._db() as conn:
        if dataset:
            rows = conn.execute(
                "SELECT * FROM feed_batches WHERE dataset=? ORDER BY created_at DESC, id DESC LIMIT ?",
                (dataset, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM feed_batches ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)
            ).fetchall()
    return [dict(r) for r in rows]
