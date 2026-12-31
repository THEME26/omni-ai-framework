"""素材库与质量实验记录（决策账本、评估记录）。写入只增不覆写。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from omni import config as cfg

ASSET_STATES = ("原始", "已解析", "已生成", "已校验", "已弃用")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS assets (
  id TEXT PRIMARY KEY,
  type TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  blob_path TEXT NOT NULL,
  parent_id TEXT,
  source TEXT NOT NULL,
  state TEXT NOT NULL,
  task_id TEXT,
  user_id INTEGER NOT NULL DEFAULT 0,
  meta TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_assets_sha_state ON assets(sha256, state, type);
CREATE INDEX IF NOT EXISTS idx_assets_task ON assets(task_id);

CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  requirement TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  dial TEXT NOT NULL,
  dispatch TEXT NOT NULL DEFAULT 'auto',
  status TEXT NOT NULL,
  rounds INTEGER NOT NULL DEFAULT 0,
  best_score REAL,
  artifact_asset TEXT,
  error TEXT,
  budget_tokens INTEGER,
  spent_tokens INTEGER NOT NULL DEFAULT 0,
  question TEXT,
  options TEXT NOT NULL DEFAULT '[]',
  recommended TEXT NOT NULL DEFAULT '',
  checkpoint TEXT,
  user_id INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  finished_at TEXT
);

CREATE TABLE IF NOT EXISTS decisions (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  round INTEGER NOT NULL DEFAULT 0,
  dtype TEXT NOT NULL,
  choice TEXT NOT NULL,
  reason TEXT,
  detail TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_decisions_task ON decisions(task_id);

CREATE TABLE IF NOT EXISTS evals (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  round INTEGER NOT NULL,
  candidate TEXT NOT NULL,
  dimension TEXT NOT NULL,
  judge TEXT NOT NULL,
  score REAL,
  reason TEXT,
  latency_ms INTEGER,
  tokens INTEGER,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_evals_task ON evals(task_id);

CREATE TABLE IF NOT EXISTS memory (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  about TEXT NOT NULL DEFAULT '',
  question TEXT NOT NULL DEFAULT '',
  options TEXT NOT NULL DEFAULT '[]',
  chosen TEXT NOT NULL DEFAULT '',
  user_id INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_kind ON memory(kind, seq DESC);

CREATE TABLE IF NOT EXISTS patterns (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  summary TEXT NOT NULL DEFAULT '',
  body TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'user',
  version INTEGER NOT NULL DEFAULT 1,
  hits INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS capabilities (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  name TEXT NOT NULL,
  version INTEGER NOT NULL DEFAULT 1,
  summary TEXT NOT NULL DEFAULT '',
  spec TEXT NOT NULL DEFAULT '{}',
  body TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT 'user',
  status TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(kind, name)
);
CREATE INDEX IF NOT EXISTS idx_caps_kind ON capabilities(kind, status);

CREATE TABLE IF NOT EXISTS evolutions (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  name TEXT NOT NULL,
  request TEXT NOT NULL DEFAULT '',
  spec TEXT NOT NULL DEFAULT '{}',
  body TEXT NOT NULL DEFAULT '',
  summary TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL,
  gate TEXT NOT NULL DEFAULT '{}',
  target TEXT NOT NULL DEFAULT '',
  tokens INTEGER NOT NULL DEFAULT 0,
  model TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  decided_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_evolutions_kind ON evolutions(kind, status);
"""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


@contextmanager
def _db() -> Iterator[sqlite3.Connection]:
    cfg.DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(cfg.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


_TASK_EXTRA_COLUMNS = {
    "budget_tokens": "INTEGER",
    "spent_tokens": "INTEGER NOT NULL DEFAULT 0",
    "question": "TEXT",
    "options": "TEXT NOT NULL DEFAULT '[]'",
    "recommended": "TEXT NOT NULL DEFAULT ''",
    "checkpoint": "TEXT",
    "dispatch": "TEXT NOT NULL DEFAULT 'auto'",
    "waiting_since": "REAL",
    "pause_kind": "TEXT",
    "pattern": "TEXT",
    "agents": "INTEGER",
    "user_id": "INTEGER NOT NULL DEFAULT 0",
}

_EXTRA_COLUMNS = {
    "assets": {"user_id": "INTEGER NOT NULL DEFAULT 0"},
    "memory": {"user_id": "INTEGER NOT NULL DEFAULT 0"},
}


def init_db() -> None:
    with _db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_SCHEMA)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        for col, ddl in _TASK_EXTRA_COLUMNS.items():
            if col not in cols:
                conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} {ddl}")
        for table, extra in _EXTRA_COLUMNS.items():
            have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            for col, ddl in extra.items():
                if col not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
        from omni import auth  # 延迟导入：auth 也依赖本模块的 _db

        auth.ensure_schema(conn)
        from omni import canvas  # 延迟导入：画布表（canvases / templates / contracts / node_runs）

        canvas.ensure_schema(conn)
        from omni import graph_runner  # 延迟导入：画布运行记录表（canvas_runs）与 node_runs 迁移

        graph_runner.ensure_schema(conn)
        from omni import collect, feed, tokens  # 延迟导入：采集、数据分发与服务令牌表

        tokens.ensure_schema(conn)
        feed.ensure_schema(conn)
        collect.ensure_schema(conn)

    try:
        os.chmod(cfg.DB_PATH, 0o600)
        if cfg.DATA_DIR.exists():
            os.chmod(cfg.DATA_DIR, 0o700)
    except OSError:
        pass


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _write_blob(content: str | bytes) -> tuple[str, str]:
    data = content.encode("utf-8") if isinstance(content, str) else content
    sha = hashlib.sha256(data).hexdigest()
    rel = f"{sha[:2]}/{sha}"
    path = cfg.BLOB_DIR / rel
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
    return sha, rel


def read_blob(rel: str) -> str:
    return (cfg.BLOB_DIR / rel).read_text(encoding="utf-8")


def read_blob_bytes(rel: str) -> bytes:
    return (cfg.BLOB_DIR / rel).read_bytes()


def put_asset(
    content: str | bytes,
    *,
    type: str = "text",
    source: str,
    state: str,
    task_id: str | None = None,
    parent_id: str | None = None,
    meta: dict[str, Any] | None = None,
    user_id: int = 0,
) -> str:
    """只增不覆写；同一用户内相同 hash + 状态 + 类型视为同一素材并去重。"""
    if state not in ASSET_STATES:
        raise ValueError(f"非法状态位: {state}")
    sha, rel = _write_blob(content)
    meta_json = json.dumps(meta or {}, ensure_ascii=False)
    with _db() as conn:
        row = conn.execute(
            "SELECT id FROM assets WHERE sha256=? AND state=? AND type=? AND user_id=? ORDER BY created_at LIMIT 1",
            (sha, state, type, int(user_id or 0)),
        ).fetchone()
        if row:
            return row["id"]
        aid = _new_id("a")
        conn.execute(
            "INSERT INTO assets(id,type,sha256,blob_path,parent_id,source,state,task_id,user_id,meta,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (aid, type, sha, rel, parent_id, source, state, task_id, int(user_id or 0), meta_json, _now()),
        )
        return aid


def promote_asset(asset_id: str, new_state: str, meta_extra: dict[str, Any] | None = None) -> str:
    """状态流转：生成新版本行，指向旧版本，不修改旧行。"""
    with _db() as conn:
        row = conn.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
    if not row:
        raise KeyError(f"素材不存在: {asset_id}")
    meta = json.loads(row["meta"])
    meta.update(meta_extra or {})
    return put_asset(
        (cfg.BLOB_DIR / row["blob_path"]).read_bytes(),
        type=row["type"],
        source=row["source"],
        state=new_state,
        task_id=row["task_id"],
        parent_id=asset_id,
        meta=meta,
    )


def get_asset(asset_id: str) -> dict | None:
    with _db() as conn:
        row = conn.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
    return _asset_row(row) if row else None


def asset_bytes(asset_id: str) -> bytes:
    a = get_asset(asset_id)
    if not a:
        raise KeyError(f"素材不存在: {asset_id}")
    return read_blob_bytes(a["blob_path"])


def asset_text(asset_id: str) -> str:
    a = get_asset(asset_id)
    if not a:
        raise KeyError(f"素材不存在: {asset_id}")
    raw = read_blob_bytes(a["blob_path"])
    if a.get("type") == "text":
        return raw.decode("utf-8", "replace")
    meta = a.get("meta") or {}
    kind = meta.get("media_type") or a.get("type") or "file"
    fname = meta.get("filename") or meta.get("title") or ""
    return f"[{kind} 素材 {asset_id}：{fname}，{len(raw)} 字节，使用 /api/assets/{asset_id}/raw 获取]"


def list_assets(limit: int = 200, user_id: int | None = None) -> list[dict]:
    with _db() as conn:
        if user_id is None:
            rows = conn.execute(
                "SELECT * FROM assets ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM assets WHERE user_id=? ORDER BY created_at DESC, id DESC LIMIT ?",
                (int(user_id), limit),
            ).fetchall()
    return [_asset_row(r) for r in rows]


def list_task_assets(task_id: str) -> list[dict]:
    with _db() as conn:
        rows = conn.execute("SELECT * FROM assets WHERE task_id=? ORDER BY created_at, id", (task_id,)).fetchall()
    return [_asset_row(r) for r in rows]


def _asset_row(r: sqlite3.Row) -> dict:
    d = dict(r)
    try:
        d["meta"] = json.loads(d.get("meta") or "{}")
    except json.JSONDecodeError:
        d["meta"] = {}
    return d


def create_task(
    task_id: str,
    requirement: str,
    fingerprint: str,
    dial: str,
    budget_tokens: int | None = None,
    dispatch: str = "auto",
    pattern: str = "",
    agents: int | None = None,
    user_id: int = 0,
) -> None:
    with _db() as conn:
        conn.execute(
            "INSERT INTO tasks(id,requirement,fingerprint,dial,dispatch,pattern,agents,budget_tokens,status,user_id,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                task_id, requirement, fingerprint, dial, dispatch, pattern, agents,
                budget_tokens, "running", int(user_id or 0), _now(),
            ),
        )


def add_usage(task_id: str, tokens: int) -> None:
    with _db() as conn:
        conn.execute("UPDATE tasks SET spent_tokens=spent_tokens+? WHERE id=?", (int(tokens), task_id))


def set_budget(task_id: str, budget_tokens: int) -> None:
    with _db() as conn:
        conn.execute("UPDATE tasks SET budget_tokens=? WHERE id=?", (int(budget_tokens), task_id))


def pause_task(
    task_id: str,
    *,
    checkpoint: dict,
    question: str,
    rounds: int,
    best_score: float | None,
    pause_kind: str = "",
    options: list[str] | None = None,
    recommended: str = "",
) -> None:
    with _db() as conn:
        conn.execute(
            "UPDATE tasks SET status='waiting', checkpoint=?, question=?, options=?, recommended=?, rounds=?,"
            " best_score=?, waiting_since=?, pause_kind=? WHERE id=?",
            (
                json.dumps(checkpoint, ensure_ascii=False),
                question,
                json.dumps(list(options or []), ensure_ascii=False),
                recommended or "",
                rounds,
                best_score,
                time.time(),
                pause_kind,
                task_id,
            ),
        )


def claim_waiting(task_id: str) -> bool:
    """原子地把 waiting 任务置为 running，成功返回 True。"""
    with _db() as conn:
        cur = conn.execute(
            "UPDATE tasks SET status='running', question=NULL, options='[]', recommended='',"
            " waiting_since=NULL, pause_kind=NULL WHERE id=? AND status='waiting'",
            (task_id,),
        )
        return cur.rowcount == 1


def finish_task(
    task_id: str,
    *,
    status: str,
    rounds: int = 0,
    best_score: float | None = None,
    artifact_asset: str | None = None,
    error: str | None = None,
    checkpoint: dict | None = None,
) -> None:
    if checkpoint is not None:
        cp_text = json.dumps(checkpoint, ensure_ascii=False)
        with _db() as conn:
            conn.execute(
                "UPDATE tasks SET status=?, rounds=?, best_score=?, artifact_asset=?, error=?, question=NULL,"
                " options='[]', recommended='', waiting_since=NULL, pause_kind=NULL, finished_at=?, checkpoint=?"
                " WHERE id=?",
                (status, rounds, best_score, artifact_asset, error, _now(), cp_text, task_id),
            )
        return
    with _db() as conn:
        conn.execute(
            "UPDATE tasks SET status=?, rounds=?, best_score=?, artifact_asset=?, error=?, question=NULL,"
            " options='[]', recommended='', waiting_since=NULL, pause_kind=NULL, finished_at=? WHERE id=?",
            (status, rounds, best_score, artifact_asset, error, _now(), task_id),
        )


def claim_done(task_id: str) -> bool:
    """原子地把 done 任务置回 running，用于在已完成任务上继续对话。"""
    with _db() as conn:
        cur = conn.execute(
            "UPDATE tasks SET status='running', finished_at=NULL, error=NULL WHERE id=? AND status='done'",
            (task_id,),
        )
        return cur.rowcount == 1


def add_decision(task_id: str, round_no: int, dtype: str, choice: str, reason: str = "", detail: dict | None = None) -> None:
    with _db() as conn:
        conn.execute(
            "INSERT INTO decisions(task_id,round,dtype,choice,reason,detail,created_at) VALUES(?,?,?,?,?,?,?)",
            (task_id, round_no, dtype, choice, reason or "", json.dumps(detail or {}, ensure_ascii=False), _now()),
        )


def add_eval(
    task_id: str,
    round_no: int,
    candidate: str,
    dimension: str,
    judge: str,
    score: float | None,
    reason: str,
    latency_ms: int,
    tokens: int,
) -> None:
    with _db() as conn:
        conn.execute(
            "INSERT INTO evals(task_id,round,candidate,dimension,judge,score,reason,latency_ms,tokens,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (task_id, round_no, candidate, dimension, judge, score, reason or "", latency_ms, tokens, _now()),
        )


def list_tasks(limit: int = 50, user_id: int | None = None) -> list[dict]:
    with _db() as conn:
        if user_id is None:
            rows = conn.execute(
                "SELECT * FROM tasks ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE user_id=? ORDER BY created_at DESC, id DESC LIMIT ?",
                (int(user_id), limit),
            ).fetchall()
    return [dict(r) for r in rows]


def get_task(task_id: str) -> dict | None:
    with _db() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return dict(row) if row else None


def task_decisions(task_id: str) -> list[dict]:
    with _db() as conn:
        rows = conn.execute("SELECT * FROM decisions WHERE task_id=? ORDER BY seq", (task_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["detail"] = json.loads(d.get("detail") or "{}")
        except json.JSONDecodeError:
            d["detail"] = {}
        out.append(d)
    return out


def task_evals(task_id: str) -> list[dict]:
    with _db() as conn:
        rows = conn.execute("SELECT * FROM evals WHERE task_id=? ORDER BY seq", (task_id,)).fetchall()
    return [dict(r) for r in rows]


def task_history(
    fingerprint: str,
    *,
    exclude_id: str | None = None,
    same_limit: int = 5,
    overall_limit: int = 30,
) -> dict:
    """派发决策用的历史：同指纹任务列表与最近已完成任务按模式统计。"""
    with _db() as conn:
        same_rows = conn.execute(
            "SELECT id,requirement,dial,dispatch,status,rounds,best_score,spent_tokens,budget_tokens"
            " FROM tasks WHERE fingerprint=? ORDER BY created_at DESC, id DESC LIMIT ?",
            (fingerprint, same_limit + 1),
        ).fetchall()
        all_rows = conn.execute(
            "SELECT id,requirement,dial,dispatch,status,rounds,best_score,spent_tokens,budget_tokens"
            " FROM tasks ORDER BY created_at DESC, id DESC LIMIT ?",
            (overall_limit + 1,),
        ).fetchall()
        same = [dict(r) for r in same_rows if r["id"] != exclude_id][:same_limit]
        recent = [dict(r) for r in all_rows if r["id"] != exclude_id][:overall_limit]
        ids = list({r["id"] for r in same + recent})
        modes: dict[str, tuple[str, int]] = {}
        if ids:
            marks = ",".join("?" * len(ids))
            for row in conn.execute(
                f"SELECT task_id, choice, detail FROM decisions WHERE dtype='dispatch' AND task_id IN ({marks}) ORDER BY seq",
                ids,
            ):
                try:
                    det = json.loads(row["detail"] or "{}")
                except json.JSONDecodeError:
                    det = {}
                modes[row["task_id"]] = (row["choice"], len(det.get("roles") or []))

    def decorate(rows: list[dict]) -> list[dict]:
        out = []
        for r in rows:
            mode, nroles = modes.get(r["id"], (r["dispatch"], 0))
            out.append(
                {
                    "task_id": r["id"],
                    "requirement": (r["requirement"] or "")[:40],
                    "dial": r["dial"],
                    "mode": mode,
                    "roles": nroles,
                    "status": r["status"],
                    "rounds": r["rounds"],
                    "score": r["best_score"],
                    "spent_tokens": r["spent_tokens"],
                    "budget_tokens": r["budget_tokens"],
                }
            )
        return out

    stats: dict[str, dict] = {}
    for key in ("single", "swarm"):
        done = [
            r
            for r in recent
            if r["status"] == "done" and modes.get(r["id"], (r["dispatch"], 0))[0] == key
        ]
        if done:
            n = len(done)
            stats[key] = {
                "count": n,
                "avg_score": round(sum(float(r["best_score"] or 0.0) for r in done) / n, 2),
                "avg_tokens": int(sum(int(r["spent_tokens"] or 0) for r in done) / n),
                "avg_rounds": round(sum(int(r["rounds"] or 0) for r in done) / n, 1),
            }
    return {"same": decorate(same), "stats": stats}


def add_memory(
    task_id: str,
    kind: str,
    about: str = "",
    *,
    question: str = "",
    options: list[str] | None = None,
    chosen: str = "",
    user_id: int = 0,
) -> int:
    """写入主记忆：case 为询问判例（问题、选项、用户当时选择），mute 为用户明确要求不再问的类别。"""
    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO memory(task_id,kind,about,question,options,chosen,user_id,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                task_id or "",
                kind,
                (about or "").strip()[:300],
                (question or "").strip()[:600],
                json.dumps(list(options or []), ensure_ascii=False),
                (chosen or "").strip()[:600],
                int(user_id or 0),
                _now(),
            ),
        )
        return int(cur.lastrowid)


def _memory_row(r: sqlite3.Row) -> dict:
    d = dict(r)
    try:
        d["options"] = json.loads(d.get("options") or "[]")
    except json.JSONDecodeError:
        d["options"] = []
    return d


def list_memory(limit: int = 50, kind: str | None = None, user_id: int | None = None) -> list[dict]:
    uid = None if user_id is None else int(user_id)
    with _db() as conn:
        if kind:
            rows = conn.execute(
                "SELECT * FROM memory WHERE kind=? AND (? IS NULL OR user_id=?) ORDER BY seq DESC LIMIT ?",
                (kind, uid, uid, int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM memory WHERE (? IS NULL OR user_id=?) ORDER BY seq DESC LIMIT ?",
                (uid, uid, int(limit)),
            ).fetchall()
    return [_memory_row(r) for r in rows]


def recent_memory(limit: int = 8, user_id: int | None = None) -> dict:
    """构造编排提示前读取的主记忆：禁问项与最近询问判例。"""
    uid = None if user_id is None else int(user_id)
    with _db() as conn:
        mutes = conn.execute(
            "SELECT * FROM memory WHERE kind='mute' AND (? IS NULL OR user_id=?) ORDER BY seq DESC LIMIT ?",
            (uid, uid, int(limit)),
        ).fetchall()
        cases = conn.execute(
            "SELECT * FROM memory WHERE kind='case' AND (? IS NULL OR user_id=?) ORDER BY seq DESC LIMIT ?",
            (uid, uid, int(limit)),
        ).fetchall()
    return {"mutes": [_memory_row(r) for r in mutes], "cases": [_memory_row(r) for r in cases]}


def overview(user_id: int | None = None) -> dict[str, Any]:
    """统计：供总览视图展示编排、评审、素材、模式与主记忆；user_id 非空时仅统计该用户的任务与素材。"""
    uid = None if user_id is None else int(user_id)
    tw = "(? IS NULL OR user_id = ?)"
    targs = (uid, uid)
    with _db() as conn:
        def scalar(sql: str, args: tuple = ()) -> Any:
            row = conn.execute(sql, args).fetchone()
            return row[0] if row else 0

        return {
            "tasks": scalar(f"SELECT COUNT(*) FROM tasks WHERE {tw}", targs),
            "done": scalar(f"SELECT COUNT(*) FROM tasks WHERE {tw} AND status='done'", targs),
            "waiting": scalar(f"SELECT COUNT(*) FROM tasks WHERE {tw} AND status='waiting'", targs),
            "failed": scalar(f"SELECT COUNT(*) FROM tasks WHERE {tw} AND status='failed'", targs),
            "rounds": scalar(f"SELECT COALESCE(SUM(rounds), 0) FROM tasks WHERE {tw}", targs),
            "avg_rounds": scalar(f"SELECT AVG(rounds) FROM tasks WHERE {tw} AND status='done'", targs),
            "tokens": scalar(f"SELECT COALESCE(SUM(spent_tokens), 0) FROM tasks WHERE {tw}", targs),
            "decisions": scalar(f"SELECT COUNT(*) FROM decisions WHERE task_id IN (SELECT id FROM tasks WHERE {tw})", targs),
            "subagents": scalar(
                f"SELECT COUNT(*) FROM assets WHERE json_extract(meta, '$.kind') = 'subagent' AND {tw}", targs
            ),
            "evals": scalar(f"SELECT COUNT(*) FROM evals WHERE task_id IN (SELECT id FROM tasks WHERE {tw})", targs),
            "avg_eval": scalar(
                f"SELECT AVG(score) FROM evals WHERE score IS NOT NULL AND task_id IN (SELECT id FROM tasks WHERE {tw})",
                targs,
            ),
            "assets": scalar(f"SELECT COUNT(*) FROM assets WHERE {tw}", targs),
            "assets_final": scalar(
                f"SELECT COUNT(*) FROM tasks WHERE {tw} AND status='done'"
                " AND artifact_asset IS NOT NULL AND artifact_asset != ''",
                targs,
            ),
            "assets_compressed": scalar(
                f"SELECT COUNT(*) FROM assets WHERE json_extract(meta, '$.digest') IS NOT NULL"
                f" AND json_extract(meta, '$.digest') != '' AND {tw}",
                targs,
            ),
            "patterns": scalar("SELECT COUNT(*) FROM patterns"),
            "pattern_hits": scalar("SELECT COALESCE(SUM(hits), 0) FROM patterns"),
            "skills": scalar("SELECT COUNT(*) FROM capabilities WHERE kind='skill'"),
            "mcp_servers": scalar("SELECT COUNT(*) FROM capabilities WHERE kind='mcp'"),
            "components": scalar("SELECT COUNT(*) FROM capabilities WHERE kind='component'"),
            "evolutions": scalar("SELECT COUNT(*) FROM evolutions"),
            "evolutions_pending": scalar("SELECT COUNT(*) FROM evolutions WHERE status='pending'"),
            "memory": scalar(f"SELECT COUNT(*) FROM memory WHERE {tw}", targs),
            "memory_cases": scalar(f"SELECT COUNT(*) FROM memory WHERE kind='case' AND {tw}", targs),
            "memory_mutes": scalar(f"SELECT COUNT(*) FROM memory WHERE kind='mute' AND {tw}", targs),
            "asset_states": {
                r["state"]: r["n"]
                for r in conn.execute(
                    f"SELECT state, COUNT(*) AS n FROM assets WHERE {tw} GROUP BY state", targs
                ).fetchall()
            },
        }


def save_pattern(name: str, body: str, summary: str = "", source: str = "user") -> dict:
    """行为模式（pattern）：同名再存即修订，版本加 1，旧版本内容被新版本取代。"""
    name = (name or "").strip()[:60]
    body = (body or "").strip()
    summary = (summary or "").strip()[:200]
    if not name:
        raise ValueError("pattern 名称不能为空")
    if not body:
        raise ValueError("pattern 内容不能为空")
    now = _now()
    with _db() as conn:
        row = conn.execute("SELECT * FROM patterns WHERE name=?", (name,)).fetchone()
        if row:
            pid = row["id"]
            conn.execute(
                "UPDATE patterns SET summary=?, body=?, version=version+1, updated_at=? WHERE id=?",
                (summary or row["summary"], body, now, pid),
            )
        else:
            pid = _new_id("p")
            conn.execute(
                "INSERT INTO patterns(id,name,summary,body,source,version,hits,created_at,updated_at)"
                " VALUES(?,?,?,?,?,1,0,?,?)",
                (pid, name, summary, body, source, now, now),
            )
    return get_pattern(pid)


def get_pattern(ref: str) -> dict | None:
    ref = (ref or "").strip()
    if not ref:
        return None
    with _db() as conn:
        row = conn.execute(
            "SELECT * FROM patterns WHERE id=? OR name=? COLLATE NOCASE ORDER BY created_at LIMIT 1",
            (ref, ref),
        ).fetchone()
    return dict(row) if row else None


def list_patterns(limit: int = 200) -> list[dict]:
    with _db() as conn:
        rows = conn.execute(
            "SELECT * FROM patterns ORDER BY updated_at DESC, id LIMIT ?", (int(limit),)
        ).fetchall()
    return [dict(r) for r in rows]


def bump_pattern_hit(pattern_id: str) -> None:
    with _db() as conn:
        conn.execute("UPDATE patterns SET hits=hits+1 WHERE id=?", (pattern_id,))


def delete_pattern(ref: str) -> bool:
    """删除 pattern（供进化回滚撤销新建项）。"""
    p = get_pattern(ref)
    if not p:
        return False
    with _db() as conn:
        conn.execute("DELETE FROM patterns WHERE id=?", (p["id"],))
    return True
