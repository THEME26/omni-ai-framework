"""服务令牌：集群节点推送/拉取数据与浏览器扩展桥接使用的 Bearer 令牌。

- 只存令牌的 SHA-256，明文仅在创建时返回一次。
- 令牌归属某个用户，带一组 scope（feed:ingest / feed:pull / bridge）。
- 与登录会话（Cookie）相互独立，供机器对机器调用。
"""
from __future__ import annotations

import hashlib
import secrets
import sqlite3
import uuid
from datetime import datetime

from omni import store

SCOPES = ("feed:ingest", "feed:pull", "bridge")
SCOPE_LABELS = {
    "feed:ingest": "推送数据到 /api/feed/ingest",
    "feed:pull": "从 /api/feed/pull 拉取数据",
    "bridge": "浏览器扩展桥接（轮询/回传任务）",
}
_SCOPE_ALIASES = {
    "ingest": "feed:ingest",
    "push": "feed:ingest",
    "pull": "feed:pull",
    "feed": "feed:ingest,feed:pull",
    "browser": "bridge",
    "extension": "bridge",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS service_tokens (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  token_hash TEXT NOT NULL UNIQUE,
  user_id INTEGER NOT NULL DEFAULT 0,
  scopes TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  last_used_at TEXT,
  revoked INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_service_tokens_user ON service_tokens(user_id);
"""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def normalize_scopes(scopes) -> list[str]:
    if isinstance(scopes, str):
        items = [s.strip() for s in scopes.replace(" ", ",").split(",") if s.strip()]
    elif isinstance(scopes, (list, tuple)):
        items = [str(s).strip() for s in scopes if str(s).strip()]
    else:
        raise ValueError("scopes 须为字符串或字符串列表")
    out: list[str] = []
    for s in items:
        expanded = _SCOPE_ALIASES.get(s.lower(), s)
        for one in expanded.split(","):
            one = one.strip()
            if not one:
                continue
            if one not in SCOPES:
                raise ValueError(f"未知 scope: {one}（可选：{', '.join(SCOPES)}）")
            if one not in out:
                out.append(one)
    if not out:
        raise ValueError("至少需要一个 scope")
    return out


def _row(row: sqlite3.Row | dict) -> dict:
    d = dict(row)
    d["scopes"] = [s for s in (d.get("scopes") or "").split(",") if s]
    return d


def add_token(name: str, scopes, user_id: int = 0) -> dict:
    """创建令牌并返回明文（仅此一次）。"""
    name = (name or "").strip()[:80]
    if not name:
        raise ValueError("令牌名称不能为空")
    scope_list = normalize_scopes(scopes)
    raw = "omni_" + secrets.token_urlsafe(24)
    tid = f"tok_{uuid.uuid4().hex[:10]}"
    now = _now()
    with store._db() as conn:
        conn.execute(
            "INSERT INTO service_tokens(id,name,token_hash,user_id,scopes,created_at,revoked)"
            " VALUES(?,?,?,?,?,?,0)",
            (tid, name, _hash(raw), int(user_id or 0), ",".join(scope_list), now),
        )
    return {
        "id": tid,
        "name": name,
        "user_id": int(user_id or 0),
        "scopes": scope_list,
        "token": raw,
        "created_at": now,
        "hint": raw[:8] + "…" + raw[-4:],
    }


def list_tokens(user_id: int | None = None) -> list[dict]:
    with store._db() as conn:
        if user_id is None:
            rows = conn.execute(
                "SELECT * FROM service_tokens ORDER BY created_at DESC, id DESC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM service_tokens WHERE user_id=? ORDER BY created_at DESC, id DESC",
                (int(user_id),),
            ).fetchall()
    out = []
    for r in rows:
        d = _row(r)
        d.pop("token_hash", None)
        d["revoked"] = bool(d.get("revoked"))
        out.append(d)
    return out


def revoke_token(ref: str, user_id: int | None = None) -> bool:
    ref = (ref or "").strip()
    if not ref:
        return False
    with store._db() as conn:
        if user_id is None:
            cur = conn.execute(
                "UPDATE service_tokens SET revoked=1 WHERE (id=? OR name=?) AND revoked=0",
                (ref, ref),
            )
        else:
            cur = conn.execute(
                "UPDATE service_tokens SET revoked=1 WHERE (id=? OR name=?) AND user_id=? AND revoked=0",
                (ref, ref, int(user_id)),
            )
        return cur.rowcount > 0


def has_scope(token: dict | None, scope: str) -> bool:
    return bool(token) and scope in (token.get("scopes") or [])


def verify_token(raw: str) -> dict | None:
    """按明文令牌查库（未吊销则返回记录并更新 last_used_at）。"""
    raw = (raw or "").strip()
    if not raw:
        return None
    with store._db() as conn:
        row = conn.execute(
            "SELECT * FROM service_tokens WHERE token_hash=? AND revoked=0",
            (_hash(raw),),
        ).fetchone()
        if not row:
            return None
        conn.execute("UPDATE service_tokens SET last_used_at=? WHERE id=?", (_now(), row["id"]))
    return _row(row)
