"""账号、会话与用户级 API Key 管理。零第三方依赖。

- 密码：PBKDF2-HMAC-SHA256（随机盐，210000 轮），不存明文。
- 会话：随机 token 放 HttpOnly Cookie，库里只存其 SHA-256。
- API Key：按用户、按 provider 存储；落库前用主密钥（data/.master_key，0600）
  做 HMAC-SHA256 计数器流加密并附 HMAC-SHA256 校验；对外只给脱敏提示。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime

from omni import config as cfg
from omni import store

PBKDF2_ITERATIONS = 210_000
SESSION_TTL_SECONDS = 7 * 24 * 3600
MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 200

_USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{1,31}$")
_PROVIDER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL UNIQUE COLLATE NOCASE,
  password_hash TEXT NOT NULL,
  is_admin INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL,
  created_at REAL NOT NULL,
  expires_at REAL NOT NULL,
  ip TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE TABLE IF NOT EXISTS api_keys (
  id TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL,
  provider TEXT NOT NULL,
  label TEXT NOT NULL DEFAULT '',
  key_enc TEXT NOT NULL,
  key_hint TEXT NOT NULL DEFAULT '',
  is_default INTEGER NOT NULL DEFAULT 0,
  uses INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  last_used_at REAL
);
CREATE INDEX IF NOT EXISTS idx_apikeys_user ON api_keys(user_id, provider);
"""

_KEY_LOCK = threading.Lock()


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def ensure_schema(conn: sqlite3.Connection) -> None:
    """建账号/会话/API Key 表（由 store.init_db 调用）。"""
    conn.executescript(_SCHEMA)


# ---------- 密码 ----------

def hash_password(password: str) -> str:
    pw = password or ""
    if len(pw) < MIN_PASSWORD_LEN:
        raise ValueError(f"密码至少 {MIN_PASSWORD_LEN} 位")
    if len(pw) > MAX_PASSWORD_LEN:
        raise ValueError("密码过长")
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt_hex, dk_hex = (stored or "").split("$")
        if algo != "pbkdf2_sha256":
            return False
        salt = bytes.fromhex(salt_hex)
        want = bytes.fromhex(dk_hex)
        got = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"), salt, int(iters))
        return hmac.compare_digest(got, want)
    except (ValueError, TypeError):
        return False


# ---------- 用户 ----------

def _norm_username(username: str) -> str:
    u = (username or "").strip()
    if not _USERNAME_RE.match(u):
        raise ValueError("用户名须为 2-32 位字母、数字或 _.-，且以字母或数字开头")
    return u


def _user_public(row: sqlite3.Row | dict) -> dict:
    return {
        "id": int(row["id"]),
        "username": row["username"],
        "is_admin": bool(row["is_admin"]),
        "created_at": row["created_at"],
    }


def create_user(username: str, password: str, *, is_admin: bool = False) -> dict:
    username = _norm_username(username)
    ph = hash_password(password)
    store.init_db()
    with store._db() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO users(username,password_hash,is_admin,created_at) VALUES(?,?,?,?)",
                (username, ph, 1 if is_admin else 0, _now()),
            )
        except sqlite3.IntegrityError:
            raise ValueError(f"用户名已存在: {username}")
        row = conn.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()
    return _user_public(row)


def get_user(user_id: int) -> dict | None:
    store.init_db()
    with store._db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id=?", (int(user_id),)).fetchone()
    return _user_public(row) if row else None


def get_user_row(username: str) -> sqlite3.Row | None:
    """按用户名取完整行（含密码哈希，仅内部认证用）。"""
    store.init_db()
    with store._db() as conn:
        return conn.execute("SELECT * FROM users WHERE username=?", ((username or "").strip(),)).fetchone()


def list_users() -> list[dict]:
    store.init_db()
    with store._db() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY id").fetchall()
        counts = {
            int(r["user_id"]): int(r["n"])
            for r in conn.execute("SELECT user_id, COUNT(*) AS n FROM api_keys GROUP BY user_id").fetchall()
        }
    out = []
    for r in rows:
        u = _user_public(r)
        u["key_count"] = counts.get(u["id"], 0)
        out.append(u)
    return out


def count_admins() -> int:
    store.init_db()
    with store._db() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM users WHERE is_admin=1").fetchone()
    return int(row["n"]) if row else 0


def set_password(user_id: int, password: str) -> bool:
    ph = hash_password(password)
    store.init_db()
    with store._db() as conn:
        cur = conn.execute("UPDATE users SET password_hash=? WHERE id=?", (ph, int(user_id)))
    return bool(cur.rowcount)


def verify_user_password(user_id: int, password: str) -> bool:
    store.init_db()
    with store._db() as conn:
        row = conn.execute("SELECT password_hash FROM users WHERE id=?", (int(user_id),)).fetchone()
    return bool(row) and verify_password(password, row["password_hash"])


def delete_user(user_id: int) -> bool:
    store.init_db()
    with store._db() as conn:
        conn.execute("DELETE FROM sessions WHERE user_id=?", (int(user_id),))
        conn.execute("DELETE FROM api_keys WHERE user_id=?", (int(user_id),))
        cur = conn.execute("DELETE FROM users WHERE id=?", (int(user_id),))
    return bool(cur.rowcount)


def authenticate(username: str, password: str) -> dict | None:
    row = get_user_row(username)
    if not row:
        # 无此用户时也做一次哈希计算，避免靠响应时间枚举用户名
        verify_password(password, f"pbkdf2_sha256${PBKDF2_ITERATIONS}${'00' * 16}${'00' * 32}")
        return None
    if not verify_password(password, row["password_hash"]):
        return None
    return _user_public(row)


# ---------- 会话 ----------

def _token_hash(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def create_session(user_id: int, ip: str = "") -> tuple[str, int]:
    token = secrets.token_urlsafe(32)
    now = time.time()
    store.init_db()
    with store._db() as conn:
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
        conn.execute(
            "INSERT INTO sessions(token_hash,user_id,created_at,expires_at,ip) VALUES(?,?,?,?,?)",
            (_token_hash(token), int(user_id), now, now + SESSION_TTL_SECONDS, (ip or "")[:64]),
        )
    return token, SESSION_TTL_SECONDS


def session_user(token: str) -> dict | None:
    if not token:
        return None
    store.init_db()
    now = time.time()
    with store._db() as conn:
        row = conn.execute(
            "SELECT u.*, s.expires_at FROM sessions s JOIN users u ON u.id = s.user_id"
            " WHERE s.token_hash=? AND s.expires_at > ?",
            (_token_hash(token), now),
        ).fetchone()
    return _user_public(row) if row else None


def delete_session(token: str) -> None:
    if not token:
        return
    store.init_db()
    with store._db() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),))


def delete_user_sessions(user_id: int, *, keep_token: str = "") -> None:
    store.init_db()
    keep = _token_hash(keep_token) if keep_token else ""
    with store._db() as conn:
        if keep:
            conn.execute("DELETE FROM sessions WHERE user_id=? AND token_hash != ?", (int(user_id), keep))
        else:
            conn.execute("DELETE FROM sessions WHERE user_id=?", (int(user_id),))


# ---------- API Key 加解密 ----------

def _master_key() -> bytes:
    path = cfg.DATA_DIR / ".master_key"
    with _KEY_LOCK:
        try:
            raw = path.read_bytes()
            if len(raw) >= 32:
                return raw[:32]
        except OSError:
            pass
        raw = b""
        if path.exists():
            try:
                raw = path.read_bytes()
            except OSError:
                raw = b""
        if len(raw) < 32:
            key = secrets.token_bytes(32)
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(key)
            except OSError:
                raise RuntimeError(f"无法写入主密钥文件: {path}")
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            return key
        return raw[:32]


def _derive(master: bytes, label: bytes) -> bytes:
    return hmac.new(master, label, hashlib.sha256).digest()


def _xor_stream(key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = bytearray(len(data))
    ctr = 0
    off = 0
    while off < len(data):
        block = hmac.new(key, nonce + ctr.to_bytes(4, "big"), hashlib.sha256).digest()
        n = min(32, len(data) - off)
        for i in range(n):
            out[off + i] = data[off + i] ^ block[i]
        off += n
        ctr += 1
    return bytes(out)


def encrypt_secret(plain: str) -> str:
    master = _master_key()
    enc_key = _derive(master, b"omni-api-key-enc")
    mac_key = _derive(master, b"omni-api-key-mac")
    nonce = secrets.token_bytes(16)
    ct = _xor_stream(enc_key, nonce, plain.encode("utf-8"))
    tag = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()
    return "v1:" + base64.urlsafe_b64encode(nonce + ct + tag).decode("ascii")


def decrypt_secret(blob: str) -> str:
    if not (blob or "").startswith("v1:"):
        raise ValueError("API Key 密文格式不合法")
    try:
        raw = base64.urlsafe_b64decode(blob[3:].encode("ascii"))
    except Exception as e:
        raise ValueError(f"API Key 密文损坏: {e}")
    if len(raw) < 16 + 32 + 1:
        raise ValueError("API Key 密文损坏")
    nonce, ct, tag = raw[:16], raw[16:-32], raw[-32:]
    master = _master_key()
    enc_key = _derive(master, b"omni-api-key-enc")
    mac_key = _derive(master, b"omni-api-key-mac")
    want = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, want):
        raise ValueError("API Key 校验失败（主密钥不匹配或数据被改动）")
    return _xor_stream(enc_key, nonce, ct).decode("utf-8")


def _hint(key: str) -> str:
    if len(key) >= 12:
        return key[:6] + "…" + key[-4:]
    if len(key) > 2:
        return "…" + key[-2:]
    return "…"


# ---------- API Key 管理 ----------

def _key_public(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "provider": row["provider"],
        "label": row["label"],
        "hint": row["key_hint"],
        "is_default": bool(row["is_default"]),
        "uses": int(row["uses"] or 0),
        "created_at": row["created_at"],
        "last_used_at": row["last_used_at"],
    }


def add_api_key(user_id: int, provider: str, key: str, label: str = "") -> dict:
    provider = (provider or "").strip()
    if not _PROVIDER_RE.match(provider):
        raise ValueError("provider 名称不合法")
    known = {p["name"] for p in cfg.list_provider_info()}
    if known and provider not in known:
        raise ValueError(f"未知 provider: {provider}（可选: {', '.join(sorted(known))}）")
    key = (key or "").strip()
    if len(key) < 8 or len(key) > 512:
        raise ValueError("API Key 长度须在 8~512 之间")
    if any(ch.isspace() for ch in key):
        raise ValueError("API Key 不能包含空白字符")
    label = (label or "").strip()[:40]
    store.init_db()
    with store._db() as conn:
        if not conn.execute("SELECT 1 FROM users WHERE id=?", (int(user_id),)).fetchone():
            raise ValueError("用户不存在")
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM api_keys WHERE user_id=? AND provider=?", (int(user_id), provider)
        ).fetchone()["n"]
        if not label:
            label = f"{provider}-{int(n) + 1}"
        kid = "k_" + secrets.token_hex(5)
        conn.execute(
            "INSERT INTO api_keys(id,user_id,provider,label,key_enc,key_hint,is_default,uses,created_at)"
            " VALUES(?,?,?,?,?,?,0,0,?)",
            (kid, int(user_id), provider, label, encrypt_secret(key), _hint(key), _now()),
        )
        row = conn.execute("SELECT * FROM api_keys WHERE id=?", (kid,)).fetchone()
    return _key_public(row)


def list_api_keys(user_id: int) -> list[dict]:
    store.init_db()
    with store._db() as conn:
        rows = conn.execute(
            "SELECT * FROM api_keys WHERE user_id=? ORDER BY provider, created_at, id", (int(user_id),)
        ).fetchall()
    return [_key_public(r) for r in rows]


def key_counts(user_id: int) -> dict[str, int]:
    store.init_db()
    with store._db() as conn:
        rows = conn.execute(
            "SELECT provider, COUNT(*) AS n FROM api_keys WHERE user_id=? GROUP BY provider", (int(user_id),)
        ).fetchall()
    return {r["provider"]: int(r["n"]) for r in rows}


def has_any_key(user_id: int) -> bool:
    store.init_db()
    with store._db() as conn:
        row = conn.execute("SELECT 1 FROM api_keys WHERE user_id=? LIMIT 1", (int(user_id),)).fetchone()
    return bool(row)


def delete_api_key(user_id: int, key_id: str) -> bool:
    store.init_db()
    with store._db() as conn:
        row = conn.execute(
            "SELECT * FROM api_keys WHERE id=? AND user_id=?", ((key_id or "").strip(), int(user_id))
        ).fetchone()
        if not row:
            return False
        conn.execute("DELETE FROM api_keys WHERE id=?", (row["id"],))
        if row["is_default"]:
            nxt = conn.execute(
                "SELECT id FROM api_keys WHERE user_id=? AND provider=? ORDER BY created_at, id LIMIT 1",
                (int(user_id), row["provider"]),
            ).fetchone()
            if nxt:
                conn.execute("UPDATE api_keys SET is_default=1 WHERE id=?", (nxt["id"],))
    return True


def set_default_api_key(user_id: int, key_id: str) -> bool:
    store.init_db()
    with store._db() as conn:
        row = conn.execute(
            "SELECT * FROM api_keys WHERE id=? AND user_id=?", ((key_id or "").strip(), int(user_id))
        ).fetchone()
        if not row:
            return False
        conn.execute(
            "UPDATE api_keys SET is_default=0 WHERE user_id=? AND provider=?", (int(user_id), row["provider"])
        )
        conn.execute("UPDATE api_keys SET is_default=1 WHERE id=?", (row["id"],))
    return True


def resolve_user_key(user_id: int, provider: str) -> str | None:
    """取用户某 provider 的可用 Key：首选（is_default）优先，否则最久未用者轮换。"""
    store.init_db()
    with store._db() as conn:
        row = conn.execute(
            "SELECT * FROM api_keys WHERE user_id=? AND provider=?"
            " ORDER BY is_default DESC, COALESCE(last_used_at, 0) ASC, rowid ASC LIMIT 1",
            (int(user_id), provider),
        ).fetchone()
        if not row:
            return None
        conn.execute(
            "UPDATE api_keys SET last_used_at=?, uses=uses+1 WHERE id=?", (time.time(), row["id"])
        )
    return decrypt_secret(row["key_enc"])
