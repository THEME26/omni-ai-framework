"""AI 公司动向与公告库：独立 SQLite 数据库（data/intel.db）+ 内置多源采集解析 + 对外查询。

与 omni 主库解耦：
- 数据库文件由 ``OMNI_INTEL_DB`` 指定，缺省 ``cfg.DATA_DIR / "intel.db"``。
- 资讯来源支持 RSS/Atom、sitemap、官方文档 Markdown 变更日志（Mintlify）、JSON/Hugging Face 模型列表、
  以及 CSS 选择器 HTML 列表；不依赖第三方库即可抓取。
- 与采集/分发总线打通：``feed.ingest_envelope`` 收到目标数据集（``OMNI_INTEL_DATASETS``，默认
  ``ai.news,ai.announcements``）时自动镜像到本库；也可直接调用 ``POST /api/intel/ingest`` 推送。
"""
from __future__ import annotations

import contextlib
import email.utils
import gzip
import hashlib
import html as html_mod
import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from omni import config as cfg
from omni import scrape

LOCAL_TZ = timezone(timedelta(hours=8))
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

CATEGORIES: list[dict[str, str]] = [
    {"key": "model", "label": "模型发布", "color": "#2563eb"},
    {"key": "announcement", "label": "官方公告", "color": "#dc2626"},
    {"key": "product", "label": "产品动态", "color": "#0891b2"},
    {"key": "open_source", "label": "开源生态", "color": "#16a34a"},
    {"key": "research", "label": "研究进展", "color": "#7c3aed"},
    {"key": "business", "label": "商业与融资", "color": "#d97706"},
    {"key": "policy", "label": "安全与政策", "color": "#db2777"},
    {"key": "other", "label": "综合动态", "color": "#64748b"},
]
CATEGORY_KEYS = {c["key"] for c in CATEGORIES}
CATEGORY_LABELS = {c["key"]: c["label"] for c in CATEGORIES}

# 预设 AI 公司库：slug、显示名、中文名、缩写徽标、主题色、地区、官网、别名/关键词、域名特征
DEFAULT_COMPANIES: list[dict[str, Any]] = [
    {"slug": "openai", "name": "OpenAI", "name_zh": "OpenAI", "monogram": "OA", "color": "#10a37f",
     "region": "us", "website": "https://openai.com", "aliases": ["gpt", "chatgpt", "sora", "o3", "o4"],
     "domains": ["openai.com"]},
    {"slug": "anthropic", "name": "Anthropic", "name_zh": "Anthropic", "monogram": "An", "color": "#d97757",
     "region": "us", "website": "https://www.anthropic.com", "aliases": ["claude", "claude code", "anthropic"],
     "domains": ["anthropic.com", "claude.ai", "claude.com"]},
    {"slug": "google", "name": "Google DeepMind", "name_zh": "谷歌 DeepMind", "monogram": "G", "color": "#4285f4",
     "region": "us", "website": "https://deepmind.google", "aliases": ["gemini", "deepmind", "谷歌", "google ai"],
     "domains": ["deepmind.google", "blog.google"]},
    {"slug": "meta", "name": "Meta AI", "name_zh": "Meta AI", "monogram": "M∞", "color": "#0668e1",
     "region": "us", "website": "https://ai.meta.com", "aliases": ["llama", "meta ai", "muse", "meta ai"],
     "domains": ["ai.meta.com", "about.fb.com"]},
    {"slug": "xai", "name": "xAI", "name_zh": "xAI", "monogram": "x", "color": "#111827",
     "region": "us", "website": "https://x.ai", "aliases": ["grok", "xai"], "domains": ["x.ai"]},
    {"slug": "mistral", "name": "Mistral AI", "name_zh": "Mistral AI", "monogram": "Mi", "color": "#ff7000",
     "region": "eu", "website": "https://mistral.ai", "aliases": ["mistral", "nemochonks", "mixtral"],
     "domains": ["mistral.ai"]},
    {"slug": "deepseek", "name": "DeepSeek", "name_zh": "DeepSeek 深度求索", "monogram": "DS", "color": "#4d6bfe",
     "region": "cn", "website": "https://www.deepseek.com", "aliases": ["deepseek", "深度求索"],
     "domains": ["deepseek.com"]},
    {"slug": "qwen", "name": "Qwen", "name_zh": "阿里 · 通义千问", "monogram": "千", "color": "#615ced",
     "region": "cn", "website": "https://qwen.ai", "aliases": ["qwen", "通义千问", "通义", "千问"],
     "domains": ["qwenlm.github.io", "qwen.ai", "tongyi.aliyun.com", "bailian.console.aliyun.com"]},
    {"slug": "moonshot", "name": "Moonshot AI", "name_zh": "月之暗面 · Kimi", "monogram": "K", "color": "#5b4bdb",
     "region": "cn", "website": "https://www.kimi.com", "aliases": ["kimi", "moonshot", "月之暗面"],
     "domains": ["moonshot.cn", "moonshot.ai", "kimi.com"]},
    {"slug": "zhipu", "name": "Zhipu AI", "name_zh": "智谱 AI · GLM", "monogram": "智", "color": "#3859ff",
     "region": "cn", "website": "https://www.zhipuai.cn", "aliases": ["glm", "智谱", "bigmodel", "z.ai"],
     "domains": ["bigmodel.cn", "zhipuai.cn", "z.ai"]},
    {"slug": "bytedance", "name": "ByteDance Seed", "name_zh": "字节跳动 · 豆包", "monogram": "豆", "color": "#325df5",
     "region": "cn", "website": "https://seed.bytedance.com/zh",
     "aliases": ["doubao", "豆包", "seedance", "seedream", "seedworld", "seed3d", "火山方舟", "seed "],
     "domains": ["bytedance.com", "doubao.com", "volcengine.com"]},
    {"slug": "minimax", "name": "MiniMax", "name_zh": "MiniMax 稀宇科技", "monogram": "MX", "color": "#f23b3b",
     "region": "cn", "website": "https://www.minimax.io", "aliases": ["minimax", "海螺", "hailuo"],
     "domains": ["minimax.io", "minimax.cn", "minimaxi.com"]},
    {"slug": "tencent", "name": "Tencent Hunyuan", "name_zh": "腾讯 · 混元", "monogram": "混", "color": "#0052d9",
     "region": "cn", "website": "https://hunyuan.tencent.com", "aliases": ["hunyuan", "混元", "hy4"],
     "domains": ["tencent.com", "qcloud.com"]},
    {"slug": "baidu", "name": "Baidu ERNIE", "name_zh": "百度 · 文心", "monogram": "文", "color": "#2932e1",
     "region": "cn", "website": "https://yiyan.baidu.com", "aliases": ["文心", "ernie", "文心一言", "文心大模型"],
     "domains": ["baidu.com"]},
    {"slug": "huggingface", "name": "Hugging Face", "name_zh": "Hugging Face", "monogram": "HF", "color": "#e39f00",
     "region": "us", "website": "https://huggingface.co", "aliases": ["hugging face", "transformers"],
     "domains": ["huggingface.co"]},
    {"slug": "nvidia", "name": "NVIDIA", "name_zh": "英伟达", "monogram": "NV", "color": "#6aa600",
     "region": "us", "website": "https://www.nvidia.com", "aliases": ["nvidia", "英伟达", "nemotron", "blackwell"],
     "domains": ["nvidia.com"]},
    {"slug": "microsoft", "name": "Microsoft AI", "name_zh": "微软 AI", "monogram": "MS", "color": "#0067b8",
     "region": "us", "website": "https://www.microsoft.com/ai", "aliases": ["copilot", "microsoft ai", "微软"],
     "domains": ["microsoft.com"]},
    {"slug": "cohere", "name": "Cohere", "name_zh": "Cohere", "monogram": "Co", "color": "#39594d",
     "region": "us", "website": "https://cohere.com", "aliases": ["cohere", "command r"], "domains": ["cohere.com"]},
    {"slug": "stability", "name": "Stability AI", "name_zh": "Stability AI", "monogram": "St", "color": "#8b5cf6",
     "region": "eu", "website": "https://stability.ai", "aliases": ["stable diffusion", "stability ai"],
     "domains": ["stability.ai"]},
    {"slug": "other", "name": "AI Industry", "name_zh": "行业综合", "monogram": "AI", "color": "#64748b",
     "region": "other", "website": "", "aliases": [], "domains": []},
]

_SCHEMA_LOCK = threading.RLock()
_SCHEMA_DONE: set[str] = set()
_PRAGMA_PATHS: set[str] = set()


class IntelError(ValueError):
    pass


def db_path() -> Path:
    custom = (os.environ.get("OMNI_INTEL_DB") or "").strip()
    return Path(custom) if custom else Path(cfg.DATA_DIR) / "intel.db"


@contextlib.contextmanager
def _db():
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    # 已处于 WAL 的数据库执行此语句不会加写锁
    cur = conn.execute("PRAGMA journal_mode=WAL")
    cur.fetchone()
    conn.execute("PRAGMA synchronous=NORMAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def root_dir() -> Path:
    return Path(__file__).resolve().parents[1]


def config_file(name: str) -> Path:
    return root_dir() / "config" / name


def ensure_schema(seed: bool | None = None) -> None:
    """幂等建表，并在空库时载入默认公司与采集源配置；可选导入随仓库分发的真实种子数据（单飞锁内完成）。"""
    p = str(db_path().resolve())
    if p in _SCHEMA_DONE:
        return
    with _SCHEMA_LOCK:
        if p in _SCHEMA_DONE:
            return
        need_seed_data = False
        with _db() as conn:
            conn.executescript("""\nCREATE TABLE IF NOT EXISTS intel_companies(
                    slug TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    name_zh TEXT NOT NULL,
                    monogram TEXT NOT NULL,
                    color TEXT NOT NULL,
                    region TEXT NOT NULL DEFAULT '',
                    website TEXT NOT NULL DEFAULT '',
                    aliases TEXT NOT NULL DEFAULT '[]',
                    domains TEXT NOT NULL DEFAULT '[]',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    sort_order INTEGER NOT NULL DEFAULT 100
                );
                CREATE TABLE IF NOT EXISTS intel_items(
                    id TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL UNIQUE,
                    company_slug TEXT NOT NULL,
                    company_name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL DEFAULT '',
                    source_name TEXT NOT NULL DEFAULT '',
                    source_id TEXT NOT NULL DEFAULT '',
                    source_kind TEXT NOT NULL DEFAULT '',
                    published_at TEXT NOT NULL DEFAULT '',
                    published_ts REAL NOT NULL DEFAULT 0,
                    discovered_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    lang TEXT NOT NULL DEFAULT '',
                    image_url TEXT NOT NULL DEFAULT '',
                    tags TEXT NOT NULL DEFAULT '[]',
                    is_official INTEGER NOT NULL DEFAULT 1,
                    is_featured INTEGER NOT NULL DEFAULT 0,
                    views INTEGER NOT NULL DEFAULT 0,
                    origin TEXT NOT NULL DEFAULT 'api',
                    raw TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_intel_items_company_ts ON intel_items(company_slug, published_ts DESC);
                CREATE INDEX IF NOT EXISTS idx_intel_items_category_ts ON intel_items(category, published_ts DESC);
                CREATE INDEX IF NOT EXISTS idx_intel_items_disc ON intel_items(discovered_at DESC);
                CREATE INDEX IF NOT EXISTS idx_intel_items_url ON intel_items(url);

                CREATE TABLE IF NOT EXISTS intel_sources(
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    company_slug TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL,
                    url TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    category TEXT NOT NULL DEFAULT '',
                    config TEXT NOT NULL DEFAULT '{}',
                    note TEXT NOT NULL DEFAULT '',
                    last_sync_at REAL,
                    last_status TEXT NOT NULL DEFAULT '',
                    last_error TEXT NOT NULL DEFAULT '',
                    last_new INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS intel_sync_logs(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_id TEXT NOT NULL,
                    source_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    added INTEGER NOT NULL DEFAULT 0,
                    updated INTEGER NOT NULL DEFAULT 0,
                    duplicates INTEGER NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT '',
                    started_at REAL NOT NULL,
                    finished_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_intel_sync_logs_time ON intel_sync_logs(started_at DESC);
                                    """)
            for i, c in enumerate(DEFAULT_COMPANIES):
                conn.execute(
                    "INSERT OR IGNORE INTO intel_companies"
                    "(slug,name,name_zh,monogram,color,region,website,aliases,domains,enabled,sort_order)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (c["slug"], c["name"], c["name_zh"], c["monogram"], c["color"], c["region"], c["website"],
                     json.dumps(c["aliases"], ensure_ascii=False), json.dumps(c["domains"], ensure_ascii=False),
                     1, i),
                )
            cnt_sources = conn.execute("SELECT COUNT(*) FROM intel_sources").fetchone()[0]
            if not cnt_sources:
                for s in load_default_sources():
                    _insert_source(conn, s)
            need_seed_data = (conn.execute("SELECT COUNT(*) FROM intel_items").fetchone()[0] == 0)
        # 先标记完成（同线程 RLock 重入 upsert_items 内的 ensure_schema 会直接返回），其他线程在锁外等待种子导入结束
        _SCHEMA_DONE.add(p)
        _ensure_digest_schema()
        if seed is None:
            seed = (os.environ.get("OMNI_INTEL_AUTO_SEED") or "1").strip().lower() not in ("0", "false", "off", "no")
        if need_seed_data and seed:
            seed_file = config_file("intel_seed.json")
            if seed_file.exists():
                try:
                    payload = json.loads(seed_file.read_text(encoding="utf-8"))
                    items = payload.get("items", payload) if isinstance(payload, (dict, list)) else []
                    if items:
                        upsert_items(items, origin="seed")
                except Exception as e:  # noqa: BLE001
                    print(f"[intel] 种子数据导入失败（不影响启动）: {e}", flush=True)


def _company_from_row(row: sqlite3.Row) -> dict:
    d = dict(row)
    for k in ("aliases", "domains"):
        try:
            d[k] = json.loads(d[k] or "[]")
        except Exception:  # noqa: BLE001
            d[k] = []
    return d


def list_companies() -> list[dict]:
    ensure_schema()
    with _db() as conn:
        rows = conn.execute("SELECT * FROM intel_companies WHERE enabled=1 ORDER BY sort_order, slug").fetchall()
    return [_company_from_row(r) for r in rows]


def _company_map() -> dict[str, dict]:
    return {c["slug"]: c for c in list_companies()}


# ---------------- 文本与日期工具 ----------------

_SCRIPT_RE = re.compile(r"<(script|style|noscript)\b[^>]*>.*?</\1>", re.S | re.I)
_TAG_RE = re.compile(r"<[^>]{1,8000}>", re.S)


def strip_html_text(s: str, max_len: int | None = None) -> str:
    if not s:
        return ""
    t = _SCRIPT_RE.sub(" ", str(s))
    t = re.sub(r"</?(?:br|p|div|li|tr|h[1-6])\b[^>]*>", " ", t, flags=re.I)
    t = _TAG_RE.sub("", t)
    t = html_mod.unescape(t)
    t = re.sub(r"\s+", " ", t).strip()
    if max_len and len(t) > max_len:
        t = t[:max_len].rstrip("；，。 、…") + "…"
    return t


def md_to_text(s: str, max_len: int | None = None, keep_newlines: bool = False) -> str:
    if not s:
        return ""
    t = re.sub(r"\\\([-+]?\w+\\\)", lambda m: m.group(0)[2:-2], str(s))
    # Mintlify / Volcengine Markdown 常见转义（\- \. \_ \[ \]）
    t = re.sub(r"\\([\-._\[\]()#*|<>])", r"\1", t)
    t = re.sub(r"<br\s*/?>", "\n" if keep_newlines else "；", t, flags=re.I)
    t = _SCRIPT_RE.sub(" ", t)
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", t)
    t = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)[^)]*\)", r"\1", t)
    t = re.sub(r"\[(?:card|/card)\]\s*", "", t, flags=re.I)
    t = re.sub(r"^>\s?", "", t, flags=re.M)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = t.replace("**", "").replace("__", "")
    t = re.sub(r"^[-*]\s+", "", t, flags=re.M)
    t = _TAG_RE.sub("", t)
    t = html_mod.unescape(t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n\s*\n+", "\n" if keep_newlines else " ", t)
    t = re.sub(r"\s*\n\s*", "；", t) if not keep_newlines else re.sub(r"\n{3,}", "\n\n", t)
    t = t.strip("； \n")
    if max_len and len(t) > max_len:
        t = t[:max_len].rstrip("；，。 ") + "…"
    return t


_MD_LINK_RE = re.compile(r"\[[^\]]+\]\((https?://[^)\s]+)[^)]*\)")


def first_md_url(text: str) -> str:
    m = _MD_LINK_RE.search(text or "")
    if not m:
        return ""
    return friendly_doc_url(m.group(1))


def friendly_doc_url(url: str) -> str:
    u = (url or "").strip().rstrip(".,;")
    if not u:
        return ""
    p = urllib.parse.urlsplit(u)
    # Mintlify 文档链接去掉 .md 后缀后是正常网页
    if p.path.endswith(".md") and any(h in p.netloc for h in ("moonshot", "minimaxi", "bigmodel", "platform.kimi")):
        u = urllib.parse.urlunsplit((p.scheme, p.netloc, p.path[:-3], p.query, ""))
    return u


def canonical_url(url: str) -> str:
    u = friendly_doc_url(url)
    if not u or not re.match(r"^https?://", u, re.I):
        return ""
    p = urllib.parse.urlsplit(u)
    q = urllib.parse.parse_qsl(p.query, keep_blank_values=True)
    q = [(k, v) for k, v in q if not k.lower().startswith(("utm_", "spm", "_hsenc", "catsconversionapi"))]
    clean_q = urllib.parse.urlencode(q)
    path = p.path or "/"
    if path != "/" and path.endswith("/") and p.netloc not in ("seed.bytedance.com",):
        pass  # 保留尾部斜杠差异交给 fingerprint 规范化
    return urllib.parse.urlunsplit((p.scheme.lower(), p.netloc.lower(), path, clean_q, ""))


_CN_DATE_RE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月(?:\s*(\d{1,2})\s*[日号])?")
_ISO_DATE_RE = re.compile(r"(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})")


def parse_datetime(v: Any, default: float | None = None) -> tuple[str, float]:
    now = time.time() if default is None else default
    dt: datetime | None = None
    if isinstance(v, bool) or v is None or v == "":
        dt = None
    elif isinstance(v, (int, float)):
        ts = float(v)
        if ts > 1e11:
            ts /= 1000.0
        if ts > 1e8:
            try:
                dt = datetime.fromtimestamp(ts, tz=LOCAL_TZ)
            except Exception:  # noqa: BLE001
                dt = None
    else:
        s = str(v).strip()
        if s:
            if re.fullmatch(r"\d{10}(?:\.\d+)?|\d{13}", s):
                ts = float(s)
                if ts > 1e11:
                    ts /= 1000.0
                dt = datetime.fromtimestamp(ts, tz=LOCAL_TZ)
            if dt is None:
                try:
                    iso = s.replace("Z", "+00:00")
                    dt = datetime.fromisoformat(iso)
                except Exception:  # noqa: BLE001
                    dt = None
            if dt is None:
                try:
                    dt = email.utils.parsedate_to_datetime(s)
                except Exception:  # noqa: BLE001
                    dt = None
            if dt is None:
                m = _CN_DATE_RE.search(s)
                if m:
                    y, mo = int(m.group(1)), int(m.group(2))
                    d = int(m.group(3)) if m.group(3) else 1
                    try:
                        dt = datetime(y, mo, d, tzinfo=LOCAL_TZ)
                    except ValueError:
                        dt = None
            if dt is None:
                m = _ISO_DATE_RE.search(s)
                if m:
                    try:
                        dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=LOCAL_TZ)
                    except ValueError:
                        dt = None
            if dt is None and re.fullmatch(r"\d{8}", s):
                try:
                    dt = datetime(int(s[:4]), int(s[4:6]), int(s[6:8]), tzinfo=LOCAL_TZ)
                except ValueError:
                    dt = None
    if dt is None:
        ts = now
        dt = datetime.fromtimestamp(ts, tz=LOCAL_TZ)
    else:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=LOCAL_TZ)
        ts = dt.timestamp()
    return dt.astimezone(LOCAL_TZ).isoformat(timespec="seconds"), ts


def slug_date(url: str, pattern: str = r"news(\d{2})(\d{2})(\d{2})") -> str:
    m = re.search(pattern, url or "")
    if not m:
        return ""
    g = m.groups()
    try:
        if len(g) == 1 and len(g[0]) == 8:
            y, mo, d = int(g[0][:4]), int(g[0][4:6]), int(g[0][6:8])
        elif len(g) == 1 and len(g[0]) == 6:
            s = g[0]
            y, mo, d = 2000 + int(s[:2]), int(s[2:4]), int(s[4:6])
        elif len(g) >= 3 and len(g[0]) == 2:
            y, mo, d = 2000 + int(g[0]), int(g[1]), int(g[2])
        else:
            y, mo, d = int(g[0]), int(g[1]), int(g[2])
        return datetime(y, mo, d, tzinfo=LOCAL_TZ).isoformat(timespec="seconds")
    except ValueError:
        return ""


# ---------------- 公司与分类识别 ----------------

def resolve_company(*texts: Any, explicit: str = "", url: str = "") -> str:
    companies = list_companies()
    ex = str(explicit or "").strip().lower()
    cmap = {c["slug"]: c for c in companies}
    if ex in cmap:
        return ex
    u = (url or "").lower()
    if u:
        for c in companies:
            for dom in c.get("domains", []):
                if dom and dom in u:
                    return c["slug"]
    # 先匹配名称/别名/中文名，按长度从长到短避免短别名误判
    hay = " " + " ".join(str(t or "") for t in texts).lower() + " "
    best = ("", 0)
    for c in companies:
        if c["slug"] == "other":
            continue
        names = [c["name"], c["name_zh"]] + c.get("aliases", [])
        for n in names:
            n = (n or "").strip().lower()
            if len(n) >= 2 and n in hay and len(n) > best[1]:
                best = (c["slug"], len(n))
    return best[0] if best[0] else "other"


def classify_category(title: str, summary: str = "", hint: str = "") -> str:
    h = (hint or "").strip().lower()
    if h in CATEGORY_KEYS:
        return h
    t = (title + " " + summary).lower()
    rules = [
        ("open_source", r"(开源|open[- ]?source|open[- ]?weights?|开放权重|模型权重|模型权重发布)"),
        ("announcement", r"(公告|通告|声明|停服|停运|下线|终止服务|产品下线|价格调整|调价|涨价|deprecat|shutdown|statement from)"),
        ("model", r"(模型.*(发布|上线|推出|开源|更新|预览)|发布.*模型|上线.*模型|new model|model.*(release|launch|preview|update)|introducing.*\b(gpt|claude|gemini|grok|llama|mistral|deepseek|qwen|kimi|glm|seedance|minimax)|\bgpt-\d|\bgrok-?\d|\bglm-?\d|deepseek-v\d|kimi-k\d|qwen\d|gemini\s*\d)"),
        ("business", r"(融资|估值|投资额|领投|跟投|并购|收购|上市|财报|营收|\bARR\b|\bfunding\b|raises? \$|valuation|acqui(hire|sition|re)|partnership.*invest)"),
        ("policy", r"(安全护栏|监管|法规|法案|伦理|风险报告| safeguards|safety framework|policy principles|regulation|constitution|保障措施)"),
        ("research", r"(论文|研究成果|研究进展|基准测试|评测榜|investigat|\bpaper\b|\bresearch\b|arxiv|preprint|benchmark.*result|科学智能|ai4s|解读|揭示)"),
        ("product", r"(产品|功能|平台|\bAPI\b|接口|上线|更新|发布|推出|升级|工具|智能体|\bagent\b|\bapp\b|feature|launch|release|update|introducing|announc|now available|chatgpt)"),
    ]
    for key, pat in rules:
        if re.search(pat, t):
            return key
    return "other"


def detect_lang(title: str, summary: str) -> str:
    cn = sum(1 for ch in (title + summary)[:200] if "\u4e00" <= ch <= "\u9fff")
    return "zh" if cn >= 4 else "en"


# ---------------- 数据入库与去重 ----------------

def _norm_tags(v: Any) -> list[str]:
    if isinstance(v, str):
        parts = re.split(r"[,，;；|]\s*", v)
        out = [p.strip() for p in parts if p.strip()]
    elif isinstance(v, (list, tuple, set)):
        out = []
        for x in v:
            if isinstance(x, str) and x.strip():
                out.append(x.strip())
            elif isinstance(x, (int, float)) and not isinstance(x, bool):
                out.append(str(x))
    else:
        out = []
    cleaned: list[str] = []
    for t in out:
        if len(t) <= 32 and not t.startswith(("region:", "arxiv:", "doi:", "paper:")) and t not in ("license:other",):
            if t not in cleaned:
                cleaned.append(t)
        if len(cleaned) >= 12:
            break
    return cleaned


def normalize_item(raw: Any, *, default_company: str = "", default_category: str = "",
                   default_source: str = "", source_id: str = "", source_kind: str = "",
                   origin: str = "api") -> dict:
    if not isinstance(raw, dict):
        raise IntelError("记录须为 JSON 对象")
    title = strip_html_text(str(raw.get("title") or raw.get("name") or ""), 300)
    if not title:
        raise IntelError("缺少 title")
    summary_raw = raw.get("summary") if raw.get("summary") is not None else (
        raw.get("description") if raw.get("description") is not None else raw.get("excerpt")
    )
    summary = strip_html_text(str(summary_raw or ""), 1200)
    if raw.get("_markdown_text"):
        summary = md_to_text(str(summary_raw or ""), 1200)
    content = str(raw.get("content") or "")
    content = content if raw.get("_markdown_text") else strip_html_text(content, 20_000)
    content = content[:50_000]
    if not summary and content:
        summary = strip_html_text(content, 360)
    elif content and len(summary) < 60 and len(content) > len(summary) + 80:
        summary = strip_html_text(content, 360)
    url = canonical_url(str(raw.get("url") or raw.get("link") or ""))
    if not url and isinstance(raw.get("links"), dict) and raw.get("links", {}).get("model"):
        url = canonical_url(str(raw["links"]["model"]))
    published_raw = (
        raw.get("published_at") or raw.get("published") or raw.get("pubDate")
        or raw.get("date") or raw.get("createdAt") or raw.get("published_date")
    )
    now = time.time()
    published_at, published_ts = parse_datetime(published_raw, default=now)
    # 防未来时间（源时钟偏差）最多留 24 小时余量
    if published_ts > now + 86400:
        published_ts = now
        published_at = datetime.fromtimestamp(now, tz=LOCAL_TZ).isoformat(timespec="seconds")

    comp_slug = resolve_company(title, summary, raw.get("tags"), explicit=str(
        raw.get("company_slug") or raw.get("company") or default_company or ""
    ), url=url)
    c = _company_map().get(comp_slug) or {}
    comp_name = str(raw.get("company_name") or c.get("name") or comp_slug)
    category = classify_category(title, summary, str(raw.get("category") or default_category or ""))

    tags = _norm_tags(raw.get("tags") or raw.get("labels"))
    cat_label = CATEGORY_LABELS.get(category, "")
    if cat_label and cat_label not in tags and len(tags) < 10:
        tags.append(cat_label)

    canonical_key = re.sub(r"https?://(www\.)?", "", url.lower()).rstrip("/") if url else ""
    fp_src = canonical_key or f"{comp_slug}|{title.lower()}|{published_at[:10]}"
    fingerprint = hashlib.sha256(fp_src.encode("utf-8")).hexdigest()[:32]

    return {
        "id": "it_" + uuid.uuid4().hex[:12],
        "fingerprint": fingerprint,
        "company_slug": comp_slug,
        "company_name": comp_name,
        "category": category,
        "title": title,
        "summary": summary,
        "content": content,
        "url": url,
        "source_name": str(raw.get("source_name") or default_source or "").strip()[:120],
        "source_id": str(raw.get("source_id") or source_id or "").strip()[:80],
        "source_kind": str(raw.get("source_kind") or source_kind or "").strip()[:24],
        "published_at": published_at,
        "published_ts": published_ts,
        "discovered_at": now,
        "updated_at": now,
        "lang": str(raw.get("lang") or detect_lang(title, summary)),
        "image_url": str(raw.get("image_url") or raw.get("image") or "").strip()[:600],
        "tags": tags,
        "is_official": 1 if raw.get("is_official", True) else 0,
        "is_featured": 1 if raw.get("is_featured", False) else 0,
        "origin": origin[:24],
        "raw": json.dumps(raw.get("raw") if isinstance(raw.get("raw"), dict) else {}, ensure_ascii=False)[:20000],
    }


def upsert_items(
    records: Iterable[dict],
    *,
    default_company: str = "",
    default_category: str = "",
    default_source: str = "",
    source_id: str = "",
    source_kind: str = "",
    origin: str = "api",
) -> dict:
    ensure_schema()
    items = list(records)
    if len(items) > 2000:
        items = items[:2000]
    for _attempt in range(4):
        try:
            rep_one = _upsert_batch(items, default_company=default_company, default_category=default_category,
                                    default_source=default_source, source_id=source_id, source_kind=source_kind,
                                    origin=origin)
            return rep_one
        except sqlite3.OperationalError as e:
            if "locked" in str(e).lower() and _attempt < 3:
                time.sleep(0.4 * (_attempt + 1))
                continue
            raise
    raise RuntimeError("unreachable")


def _upsert_batch(
    items: list[Any], *, default_company: str = "", default_category: str = "",
    default_source: str = "", source_id: str = "", source_kind: str = "", origin: str = "api",
) -> dict:
    ins = upd = dup = 0
    rejected: list[dict] = []
    ids: list[str] = []
    cols = [
        "id", "fingerprint", "company_slug", "company_name", "category", "title", "summary", "content",
        "url", "source_name", "source_id", "source_kind", "published_at", "published_ts", "discovered_at",
        "updated_at", "lang", "image_url", "tags", "is_official", "is_featured", "views", "origin", "raw",
    ]
    with _db() as conn:
        for i, raw in enumerate(items):
            try:
                it = normalize_item(
                    raw, default_company=default_company, default_category=default_category,
                    default_source=default_source, source_id=source_id, source_kind=source_kind, origin=origin,
                )
            except (IntelError, TypeError, ValueError) as e:
                rejected.append({"index": i, "error": str(e)})
                continue
            row = conn.execute(
                "SELECT * FROM intel_items WHERE fingerprint=? OR (url!='' AND url=?)",
                (it["fingerprint"], it["url"]),
            ).fetchone()
            if row:
                changed = False
                # 如果已有记录摘要/正文为空而新记录更完整，则补全（不覆盖人工标记的置顶/浏览数）
                fill = {}
                if len(it["summary"]) > len(row["summary"] or "") + 20:
                    fill["summary"] = it["summary"]
                if len(it["content"]) > len(row["content"] or "") + 40:
                    fill["content"] = it["content"]
                if not row["image_url"] and it["image_url"]:
                    fill["image_url"] = it["image_url"]
                if it["is_featured"] and not row["is_featured"]:
                    fill["is_featured"] = 1
                # 源里给出了明确的发布时间且与库里不同（例如曾用抓取时间兜底），优先保留真实发布时间
                if raw.get("published_at") and it["published_at"][:10] != (row["published_at"] or "")[:10]:
                    if it["published_ts"] > row["published_ts"]:
                        fill["published_at"] = it["published_at"]
                        fill["published_ts"] = it["published_ts"]
                if fill:
                    fill["updated_at"] = time.time()
                    sets = ",".join(f"{k}=?" for k in fill)
                    conn.execute(
                        f"UPDATE intel_items SET {sets} WHERE id=?",
                        (*fill.values(), row["id"]),
                    )
                    ids.append(row["id"])
                    upd += 1
                else:
                    ids.append(row["id"])
                    dup += 1
                continue
            it["views"] = 0
            vals = []
            for k in cols:
                v = it[k]
                if k == "tags":
                    v = json.dumps(v, ensure_ascii=False)
                vals.append(v)
            conn.execute(
                f"INSERT INTO intel_items({','.join(cols)}) VALUES({','.join('?' for _ in cols)})", vals
            )
            ins += 1
            ids.append(it["id"])
    return {"ok": True, "inserted": ins, "updated": upd, "duplicates": dup,
            "rejected": rejected, "received": len(items), "ids": ids}


def ingest_payload(payload: Any, *, default_company: str = "", default_source: str = "") -> dict:
    """接收单条记录、记录数组、{records:[...]} 或 omni.feed.v1 信封。"""
    records: list[Any]
    company = default_company
    source = default_source
    if isinstance(payload, list):
        records = payload
    elif isinstance(payload, dict):
        if "records" in payload:
            records = payload.get("records") if isinstance(payload.get("records"), list) else []
            company = str(payload.get("company") or payload.get("company_slug") or company)
            source = str(payload.get("source") or payload.get("source_name") or source)
        elif payload.get("title"):
            records = [payload]
        else:
            raise IntelError("请求体需包含 records 数组或 title 字段")
    else:
        raise IntelError("请求体须为对象或数组")
    mapped = []
    for r in records:
        if isinstance(r, dict) and not company and r.get("company"):
            mapped.append(r)
        else:
            m = dict(r) if isinstance(r, dict) else r
            if isinstance(m, dict) and company and not m.get("company") and not m.get("company_slug"):
                m["company_slug"] = company
            mapped.append(m)
    return upsert_items(mapped, default_company=company, default_source=source, origin="api")


# ---------------- 查询接口 ----------------

def _item_out(row: sqlite3.Row, with_content: bool = False) -> dict:
    d = dict(row)
    try:
        d["tags"] = json.loads(d.get("tags") or "[]")
    except Exception:  # noqa: BLE001
        d["tags"] = []
    d["is_official"] = bool(d.get("is_official"))
    d["is_featured"] = bool(d.get("is_featured"))
    if not with_content:
        d.pop("content", None)
        d.pop("raw", None)
    else:
        try:
            d["raw"] = json.loads(d.get("raw") or "{}")
        except Exception:  # noqa: BLE001
            d["raw"] = {}
    d["category_label"] = CATEGORY_LABELS.get(d["category"], d["category"])
    return d


def list_items(
    *,
    company: str = "",
    category: str = "",
    q: str = "",
    tag: str = "",
    days: float | None = None,
    official: bool | None = None,
    sort: str = "latest",
    page: int = 1,
    page_size: int = 20,
    ids: list[str] | None = None,
) -> dict:
    ensure_schema()
    page = max(1, int(page or 1))
    page_size = max(1, min(100, int(page_size or 20)))
    where: list[str] = []
    args: list[Any] = []
    if ids:
        placeholders = ",".join("?" for _ in ids)
        where.append(f"id IN ({placeholders})")
        args.extend(ids)
    if company and company != "all":
        slugs = [s.strip() for s in str(company).split(",") if s.strip()]
        if slugs:
            where.append("company_slug IN (" + ",".join("?" for _ in slugs) + ")")
            args.extend(slugs)
    if category and category != "all":
        where.append("category=?")
        args.append(category)
    if official is True:
        where.append("is_official=1")
    if days and float(days) > 0:
        where.append("published_ts >= ?")
        args.append(time.time() - float(days) * 86400)
    if tag:
        where.append("tags LIKE ?")
        args.append(f"%{tag}%")
    if q:
        qv = q.strip()[:120]
        if qv:
            where.append("(title LIKE ? OR summary LIKE ? OR company_name LIKE ? OR tags LIKE ?)")
            like = f"%{qv}%"
            args.extend([like, like, like, like])
    wsql = ("WHERE " + " AND ".join(where)) if where else ""
    order = "published_ts DESC, discovered_at DESC"
    if sort in ("collected", "discovered", "new"):
        order = "discovered_at DESC, published_ts DESC"
    elif sort in ("views", "hot"):
        order = "views DESC, published_ts DESC"
    with _db() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM intel_items {wsql}", args).fetchone()[0]
        rows = conn.execute(
            f"SELECT * FROM intel_items {wsql} ORDER BY {order} LIMIT ? OFFSET ?",
            (*args, page_size, (page - 1) * page_size),
        ).fetchall()
    pages = max(1, (total + page_size - 1) // page_size)
    return {
        "total": total, "page": page, "page_size": page_size, "pages": pages,
        "has_more": page < pages, "items": [_item_out(r) for r in rows],
    }


def get_item(item_id: str, *, increment: bool = False) -> dict | None:
    ensure_schema()
    with _db() as conn:
        if increment:
            conn.execute("UPDATE intel_items SET views=views+1 WHERE id=?", (item_id,))
        r = conn.execute("SELECT * FROM intel_items WHERE id=?", (item_id,)).fetchone()
        if not r:
            return None
        item = _item_out(r, with_content=True)
        rel = conn.execute(
            "SELECT * FROM intel_items WHERE company_slug=? AND id!=? ORDER BY published_ts DESC LIMIT 4",
            (item["company_slug"], item_id),
        ).fetchall()
        item["related"] = [_item_out(x) for x in rel]
        comp = conn.execute("SELECT * FROM intel_companies WHERE slug=?", (item["company_slug"],)).fetchone()
        item["company"] = _company_from_row(comp) if comp else None
        return item


def update_item(item_id: str, fields: dict) -> dict | None:
    allow = {}
    for k in ("title", "summary", "category", "is_featured", "is_official", "tags"):
        if k in fields:
            allow[k] = fields[k]
    if "category" in allow and allow["category"] not in CATEGORY_KEYS:
        raise IntelError(f"非法分类: {allow['category']}")
    if "title" in allow:
        allow["title"] = strip_html_text(str(allow["title"]), 300)
        if not allow["title"]:
            raise IntelError("标题不能为空")
    if "tags" in allow:
        allow["tags"] = json.dumps(_norm_tags(allow["tags"]), ensure_ascii=False)
    for k in ("is_featured", "is_official"):
        if k in allow:
            allow[k] = 1 if allow[k] else 0
    if not allow:
        return get_item(item_id)
    allow["updated_at"] = time.time()
    sets = ",".join(f"{k}=?" for k in allow)
    with _db() as conn:
        cur = conn.execute(f"UPDATE intel_items SET {sets} WHERE id=?", (*allow.values(), item_id))
        if not cur.rowcount:
            return None
    return get_item(item_id)


def delete_item(item_id: str) -> bool:
    ensure_schema()
    with _db() as conn:
        cur = conn.execute("DELETE FROM intel_items WHERE id=?", (item_id,))
        return cur.rowcount > 0


def list_companies_stats() -> list[dict]:
    ensure_schema()
    with _db() as conn:
        rows = conn.execute(
            """
            SELECT c.*,
                   COUNT(i.id) AS count,
                   COALESCE(SUM(CASE WHEN i.published_ts >= ? THEN 1 ELSE 0 END), 0) AS week_count,
                   MAX(i.published_ts) AS last_ts
            FROM intel_companies c
            LEFT JOIN intel_items i ON i.company_slug = c.slug
            WHERE c.enabled=1
            GROUP BY c.slug
            ORDER BY CASE WHEN c.slug='other' THEN 1 ELSE 0 END, count DESC, c.sort_order
            """,
            (time.time() - 7 * 86400,),
        ).fetchall()
        latest = conn.execute(
            "SELECT company_slug, title, published_at FROM intel_items ORDER BY published_ts DESC"
        ).fetchall()
    first_by_company: dict[str, sqlite3.Row] = {}
    for r in latest:
        first_by_company.setdefault(r["company_slug"], r)
    out = []
    for r in rows:
        c = _company_from_row({k: r[k] for k in r.keys() if k in (
            "slug", "name", "name_zh", "monogram", "color", "region", "website", "aliases", "domains", "enabled", "sort_order"
        )})
        lr = first_by_company.get(c["slug"])
        c.update({
            "count": int(r["count"] or 0),
            "week_count": int(r["week_count"] or 0),
            "last_ts": float(r["last_ts"] or 0),
            "last_title": lr["title"] if lr else "",
            "last_published_at": lr["published_at"] if lr else "",
        })
        out.append(c)
    return out


def overview() -> dict:
    ensure_schema()
    now = time.time()
    with _db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM intel_items").fetchone()[0]
        day1 = conn.execute("SELECT COUNT(*) FROM intel_items WHERE published_ts >= ?", (now - 86400,)).fetchone()[0]
        week = conn.execute("SELECT COUNT(*) FROM intel_items WHERE published_ts >= ?", (now - 7 * 86400,)).fetchone()[0]
        official = conn.execute("SELECT COUNT(*) FROM intel_items WHERE is_official=1").fetchone()[0]
        n_comp = conn.execute("SELECT COUNT(DISTINCT company_slug) FROM intel_items WHERE company_slug!='other'").fetchone()[0]
        cat_rows = conn.execute("SELECT category, COUNT(*) AS n FROM intel_items GROUP BY category").fetchall()
        tag_rows = conn.execute("SELECT tags FROM intel_items ORDER BY published_ts DESC LIMIT 500").fetchall()
        feat = conn.execute(
            "SELECT * FROM intel_items WHERE is_featured=1 ORDER BY published_ts DESC LIMIT 5"
        ).fetchall()
        if not feat:
            feat = conn.execute(
                "SELECT * FROM intel_items WHERE category IN ('model','announcement') ORDER BY published_ts DESC LIMIT 5"
            ).fetchall()
        ann = conn.execute(
            "SELECT * FROM intel_items WHERE category='announcement' ORDER BY published_ts DESC LIMIT 6"
        ).fetchall()
        last_sync = conn.execute("SELECT MAX(last_sync_at) AS m FROM intel_sources").fetchone()["m"]
    tag_counts: dict[str, int] = {}
    for r in tag_rows:
        try:
            for t in json.loads(r["tags"] or "[]"):
                tag_counts[t] = tag_counts.get(t, 0) + 1
        except Exception:  # noqa: BLE001
            pass
    cat_map = {c["key"]: c for c in CATEGORIES}
    by_cat = [{"key": k, "label": cat_map[k]["label"], "color": cat_map[k]["color"], "count": int(r["n"])}
              for r in cat_rows for k in [r["category"]] if k in cat_map]
    by_cat.sort(key=lambda x: -x["count"])
    top_tags = sorted(tag_counts.items(), key=lambda x: (-x[1], x[0]))[:28]
    return {
        "ok": True,
        "db": str(db_path()),
        "stats": {"total": total, "day1": day1, "week": week, "official": official, "companies": n_comp},
        "companies": list_companies_stats(),
        "categories": by_cat,
        "top_tags": [{"tag": t, "count": n} for t, n in top_tags],
        "featured": [_item_out(r) for r in feat],
        "announcements": [_item_out(r) for r in ann],
        "last_sync_at": last_sync,
        "categories_meta": CATEGORIES,
    }


# ---------------- 数据源管理 ----------------

def load_default_sources() -> list[dict]:
    f = config_file("intel_sources.json")
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    return []


def _source_out(row: sqlite3.Row) -> dict:
    d = dict(row)
    try:
        d["config"] = json.loads(d.get("config") or "{}")
    except Exception:  # noqa: BLE001
        d["config"] = {}
    d["enabled"] = bool(d["enabled"])
    return d


def _insert_source(conn: sqlite3.Connection, s: dict) -> str:
    sid = s.get("id") or "src_" + uuid.uuid4().hex[:10]
    cfg_obj = s.get("config") or {}
    conn.execute(
        "INSERT OR IGNORE INTO intel_sources(id,name,company_slug,kind,url,enabled,category,config,note,created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)",
        (sid, s.get("name", sid), s.get("company_slug", ""), s.get("kind", "rss"), s.get("url", ""),
         1 if s.get("enabled", True) else 0, s.get("category", ""),
         json.dumps(cfg_obj, ensure_ascii=False), s.get("note", ""), time.time()),
    )
    return sid


def list_sources(include_disabled: bool = True) -> list[dict]:
    ensure_schema()
    sql = "SELECT * FROM intel_sources" + ("" if include_disabled else " WHERE enabled=1") + " ORDER BY enabled DESC, rowid"
    with _db() as conn:
        return [_source_out(r) for r in conn.execute(sql).fetchall()]


def sync_logs(limit: int = 20) -> list[dict]:
    ensure_schema()
    with _db() as conn:
        rows = conn.execute("SELECT * FROM intel_sync_logs ORDER BY started_at DESC LIMIT ?", (int(limit),)).fetchall()
    return [dict(r) for r in rows]


# ---------------- 网络与解析 ----------------

def fetch_url(url: str, timeout: float = 20, max_bytes: int = 8_000_000) -> str:
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            return _fetch_once(url, timeout=timeout, max_bytes=max_bytes)
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(1.2 * (attempt + 1))
                continue
            raise
        except (TimeoutError, ConnectionError, urllib.error.URLError, EOFError) as e:
            last_err = e
            if attempt < 2:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise
    raise last_err if last_err else RuntimeError("fetch failed")


def _fetch_once(url: str, timeout: float = 20, max_bytes: int = 8_000_000) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept-Encoding": "gzip",
            "Accept": "text/html,application/xhtml+xml,application/xml,text/xml,text/markdown,application/json,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(max_bytes + 1)
        enc = (r.headers.get("Content-Encoding") or "").lower()
        if enc == "gzip" or data[:2] == b"\x1f\x8b":
            data = gzip.decompress(data)
        ctype = r.headers.get("Content-Type") or ""
    data = data[:max_bytes]
    m = re.search(r"charset=([A-Za-z0-9_-]+)", ctype, re.I)
    for charset in [m.group(1) if m else "", "utf-8", "utf-16", "gb18030"]:
        if not charset:
            continue
        try:
            return data.decode(charset)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "replace")


def _xml_local(tag: str) -> str:
    return tag.split("}")[-1] if "}" in tag else tag


def _child_text(el: ET.Element, *names: str) -> str:
    lowered = [n.lower() for n in names]
    # 优先匹配无命名空间的精确标签，避免 media:description 抢占 <description>
    for child in list(el):
        if str(child.tag).lower() in lowered and (child.text or "").strip():
            return (child.text or "").strip()
    for child in list(el):
        if _xml_local(child.tag).lower() in lowered and (child.text or "").strip():
            return (child.text or "").strip()
    return ""


def _child_image(el: ET.Element) -> str:
    for child in el.iter():
        loc = _xml_local(child.tag).lower()
        if loc in ("thumbnail", "content", "enclosure"):
            u = child.attrib.get("url") or child.attrib.get("href") or ""
            ctype = child.attrib.get("type") or ""
            medium = child.attrib.get("medium") or ""
            if u and u.startswith("http") and ("image" in ctype or medium == "image" or loc != "enclosure"):
                return u
    return ""


def _atom_link(el: ET.Element) -> str:
    fallback = ""
    for child in list(el):
        if _xml_local(child.tag).lower() == "link":
            href = child.attrib.get("href") or (child.text or "").strip()
            rel = child.attrib.get("rel") or "alternate"
            if rel == "alternate" and href:
                return href
            if href and not fallback:
                fallback = href
    return fallback


def parse_rss(text: str, *, max_items: int = 30) -> list[dict]:
    root = ET.fromstring(text.encode("utf-8") if isinstance(text, str) else text)
    items = [el for el in root.iter() if _xml_local(el.tag).lower() in ("item", "entry")]
    out: list[dict] = []
    for el in items[:max_items]:
        link = _child_text(el, "link") or _atom_link(el)
        if not link or not link.startswith("http"):
            for c in list(el):
                if _xml_local(c.tag).lower() == "link" and c.attrib.get("href"):
                    link = c.attrib["href"]
                    break
        title = _child_text(el, "title")
        desc = _child_text(el, "description", "summary")
        content = _child_text(el, "encoded", "content")
        pub = _child_text(el, "pubDate", "published", "updated", "date")
        cats = []
        for c in list(el):
            if _xml_local(c.tag).lower() == "category":
                v = c.attrib.get("term") or (c.text or "").strip()
                if v:
                    cats.append(v)
        summary = strip_html_text(desc, 1200) or strip_html_text(content, 1200)
        body = strip_html_text(content, 20_000)
        if summary and summary not in body:
            body = (summary + "\n\n" + body).strip()
        img = _child_image(el)
        if not img:
            m = re.search(r'<img[^>]+src=["\'](https?://[^"\']+)', content or desc or "")
            if m:
                img = m.group(1)
        out.append({
            "title": title, "summary": summary, "content": body, "url": link,
            "published_at": pub, "tags": cats, "image_url": img,
        })
    return out


def _parse_page_detail(html_text: str, url: str, cfg_src: dict) -> dict:
    clean = _SCRIPT_RE.sub(" ", html_text)
    root = scrape.parse_html(clean)
    meta: dict[str, str] = {}
    for m in scrape.select(root, "meta"):
        k = (m.attrs.get("property") or m.attrs.get("name") or "").lower()
        if k and m.attrs.get("content") and k not in meta:
            meta[k] = m.attrs["content"]
    title = meta.get("og:title") or meta.get("twitter:title") or ""
    ttag = scrape.select(root, "title")
    if not title and ttag:
        title = ttag[0].text()
    if cfg_src.get("strip_title_suffix", True):
        for sep in (" | ", " — ", " – ", " - "):
            if sep in title and title.split(sep)[0].strip():
                title = title.split(sep)[0].strip()
                break
    title = title.replace("\u200b", "").strip()
    summary = meta.get("og:description") or meta.get("twitter:description") or meta.get("description") or ""
    summary = strip_html_text(summary, 1200)
    pub = (
        meta.get("article:published_time") or meta.get("published_time") or meta.get("publish_date")
        or meta.get("date") or ""
    )
    body_text = ""
    if not pub or cfg_src.get("date_regex") or cfg_src.get("date_from_text"):
        for sel in ("article", "main", "#content", "body"):
            nodes = scrape.select(root, sel)
            if nodes:
                body_text = nodes[0].text()[:40_000]
                break
        else:
            body_text = root.text()[:40_000]
        if cfg_src.get("date_regex"):
            dm = re.search(cfg_src["date_regex"], body_text)
            if dm:
                pub = dm.group(1) if dm.groups() else dm.group(0)
        if not pub and cfg_src.get("date_from_text"):
            dm = re.search(r"(20\d{2}[./-]\d{1,2}[./-]\d{1,2})", body_text)
            if dm:
                pub = dm.group(1)
    paras = []
    for sel in ("article p", "main p"):
        nodes = scrape.select(root, sel)
        for n in nodes[:8]:
            txt = n.text()
            if len(txt) >= 30:
                paras.append(txt)
        if paras:
            break
    content = "\n\n".join(paras)[:12000]
    img = meta.get("og:image") or meta.get("twitter:image") or ""
    return {"title": title, "summary": summary or content[:500], "content": content, "published_at": pub, "image_url": img}


def parse_sitemap_items(text: str, source_cfg: dict, *, timeout: float = 20) -> list[dict]:
    root = ET.fromstring(text.encode("utf-8"))
    url_filter = source_cfg.get("url_filter") or ""
    url_regex = source_cfg.get("url_regex") or ""
    exclude = source_cfg.get("exclude") or []
    limit = int(source_cfg.get("limit") or 20)
    limit = max(1, min(60, limit))
    cand: list[dict] = []
    for el in root.iter():
        if _xml_local(el.tag).lower() != "url":
            continue
        loc = _child_text(el, "loc")
        lastmod = _child_text(el, "lastmod")
        if not loc:
            continue
        if url_filter and url_filter not in loc:
            continue
        if url_regex and not re.search(url_regex, loc):
            continue
        if any(x in loc for x in exclude):
            continue
        sd = slug_date(loc, source_cfg["date_slug_regex"]) if source_cfg.get("date_slug_regex") else ""
        cand.append({"url": loc, "lastmod": lastmod, "slug_date": sd, "ts": parse_datetime(sd or lastmod)[1] if (sd or lastmod) else 0})
    cand.sort(key=lambda x: x["ts"], reverse=True)
    cand = cand[:limit]
    fetch_details = source_cfg.get("fetch_details", True)
    results: list[dict] = []

    def work(c: dict) -> dict:
        item = {"url": c["url"], "published_at": c["slug_date"] or c["lastmod"], "raw": {"sitemap_lastmod": c["lastmod"]}}
        if fetch_details:
            try:
                h = fetch_url(c["url"], timeout=min(timeout, 14))
                d = _parse_page_detail(h, c["url"], source_cfg)
                for k in ("title", "summary", "content", "image_url"):
                    if d.get(k):
                        item[k] = d[k]
                if d.get("published_at"):
                    item["published_at"] = d["published_at"]
                elif c.get("slug_date"):
                    item["published_at"] = c["slug_date"]
            except Exception as e:  # noqa: BLE001
                item["_detail_error"] = str(e)[:200]
        if not item.get("title"):
            # 用路径最后一段生成可读标题（英文 slug）
            slug = c["url"].rstrip("/").rsplit("/", 1)[-1]
            if slug.startswith("news") and len(slug) > 8:
                slug = ""
            item["title"] = slug.replace("-", " ").strip() or ""
        return item

    workers = max(1, min(4, int(source_cfg.get("workers") or 4)))
    if fetch_details:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            results = list(ex.map(work, cand))
    else:
        results = [work(c) for c in cand]
    return [r for r in results if r.get("title")]


_MD_ESCAPED_LINE = re.compile(r"^\*\*(\d{4}\s*年\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号])?|\d{4}-\d{1,2}-\d{1,2})\*\*\s*$")
_MD_DATE_HEADING = re.compile(r"^#{2,3}\s+(\d{4}\s*年\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号])?|\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{6})\s*$")
_MD_SUBHEADING = re.compile(r"^###\s+(.+?)\s*$")
_MD_MONTH_YM = re.compile(r"^##\s+(\d{4})(\d{2})\s*$")


def _clean_md_lines(lines: list[str]) -> str:
    joined = "\n".join(lines).strip()
    return md_to_text(joined, max_len=1600)


def parse_markdown_changelog(text: str, source_cfg: dict) -> list[dict]:
    t = text.lstrip("\ufeff")
    t = re.sub(r"^---\s*\n.*?\n---\s*\n", "", t, count=1, flags=re.S)
    # 去掉文件开头的 Documentation Index 引用块
    t = re.sub(r"^(?:>[^\n]*\n)+\s*(?=# )", "", t)
    mode = source_cfg.get("mode") or "auto"
    canonical = source_cfg.get("canonical_url") or source_cfg.get("url") or ""
    limit = max(1, min(80, int(source_cfg.get("limit") or 20)))

    if mode == "auto":
        if re.search(r"^##\s+\d{6}\s*$", t, re.M):
            mode = "table"
        elif any(_MD_DATE_HEADING.match(ln.strip()) for ln in t.splitlines()):
            mode = "date_heading"
        elif re.search(r"^###\s+\S", t, re.M) and re.search(r"^\*\*\d{4}", t, re.M):
            mode = "subheading"
        else:
            mode = "bold_title"

    items: list[dict] = []

    if mode == "table":
        month_date = ""
        headers: list[str] = []
        idx_title = int(source_cfg.get("title_col", -1))
        idx_summary = int(source_cfg.get("summary_col", -1))
        row_filters = source_cfg.get("row_filter") or []
        page_url = source_cfg.get("page_url") or canonical.replace(".md", "")
        for raw_ln in t.splitlines():
            ln = raw_ln.strip()
            mm = _MD_MONTH_YM.match(ln)
            if mm:
                month_date = f"{mm.group(1)}-{mm.group(2)}-01"
                headers = []
                continue
            if re.match(r"^#{1,3}\s+", ln):
                if not mm:
                    headers = []
                continue
            if not ln.startswith("|"):
                continue
            cells = [c.strip() for c in ln.strip("|").split("|")]
            if cells and all(re.fullmatch(r":?-{2,}:?", c.replace(" ", "")) for c in cells if c):
                continue
            plain = [md_to_text(c) for c in cells]
            if not headers:
                if not any(k in plain for k in ("模型 ID", "功能模块", "提供方")):
                    continue
                headers = plain
                if source_cfg.get("title_col") is not None:
                    idx_title = int(source_cfg["title_col"])
                elif "模型 ID" in headers:
                    idx_title = headers.index("模型 ID")
                else:
                    idx_title = 0
                if source_cfg.get("summary_col") is not None:
                    idx_summary = int(source_cfg["summary_col"])
                elif "版本说明" in headers:
                    idx_summary = headers.index("版本说明")
                else:
                    idx_summary = 1 if len(headers) > 1 else 0
                continue
            if idx_title >= len(plain) or idx_summary >= len(plain):
                continue
            raw_join = " ".join(cells)
            if row_filters and not any(k in raw_join for k in row_filters):
                continue
            title_cell = md_to_text(cells[idx_title], max_len=90)
            summary_cell = md_to_text(cells[idx_summary], max_len=900)
            is_model_table = bool(headers and len(headers) > idx_title and headers[idx_title] == "模型 ID")
            extra_cell = md_to_text(cells[3], max_len=500) if (is_model_table and len(cells) > 3) else ""
            kind_col = ""
            if is_model_table and "模型类型" in headers:
                ttype_idx = headers.index("模型类型")
                if 0 <= ttype_idx < len(plain):
                    kind_col = plain[ttype_idx]
            if is_model_table:
                title = f"{title_cell} · {kind_col}" if kind_col and kind_col not in title_cell else title_cell
            else:
                title = f"{title_cell} 更新" if not any(w in title_cell for w in ("更新", "发布", "上线")) else title_cell
            summary = summary_cell
            if extra_cell and extra_cell != summary_cell and extra_cell not in summary_cell:
                prefix = summary_cell if summary_cell and summary_cell not in ("新发布", "更新") else ""
                summary = ((prefix + "；") if prefix else "") + extra_cell
            if summary in ("新发布", "更新") or not summary:
                summary = f"{title_cell} 发布新动态（{summary}）。" if summary else f"{title_cell} 官方发布动态。"
            pub = ""
            ym = re.search(r"(?<!\d)(\d{6})(?!\d)", title_cell)
            if ym:
                yy, mo, dd = int(ym.group(1)[:2]), int(ym.group(1)[2:4]), int(ym.group(1)[4:6])
                try:
                    pub = datetime(2000 + yy, mo, dd, tzinfo=LOCAL_TZ).isoformat(timespec="seconds")
                except ValueError:
                    pub = ""
            if not pub:
                pub = month_date
            url = first_md_url(raw_join) or page_url
            items.append({"title": title, "summary": summary, "url": url, "published_at": pub,
                          "raw": {"row": plain}})
            if len(items) >= limit:
                break
        return items

    if mode == "date_heading":
        cur_date = ""
        cur_block_lines: list[str] = []
        blocks: list[tuple[str, list[str]]] = []
        for ln in t.splitlines():
            s = ln.strip()
            m = _MD_DATE_HEADING.match(s)
            if m:
                if cur_date and cur_block_lines:
                    blocks.append((cur_date, cur_block_lines))
                cur_date = m.group(1)
                cur_block_lines = []
            elif re.match(r"^#{1,2}\s+", s):
                if cur_date and cur_block_lines:
                    blocks.append((cur_date, cur_block_lines))
                    cur_block_lines = []
                cur_date = ""
            elif cur_date:
                cur_block_lines.append(s)
        if cur_date and cur_block_lines:
            blocks.append((cur_date, cur_block_lines))
        for date_s, lines in blocks:
            body = [l for l in lines if l.strip()]
            joined = "\n".join(body)
            mcard = re.search(r"\[card\]\s*\[([^\]]+)\]\(([^)]+)\)", joined)
            pub_iso, _ = parse_datetime(date_s)
            if mcard:
                title = md_to_text(mcard.group(1), max_len=150)
                link = mcard.group(2)
                rest = "\n".join(l for l in body if "[card]" not in l)
                summary = md_to_text(rest, max_len=900)
            else:
                clean_bullets = [md_to_text(re.sub(r"^[-*]\s*", "", l.strip()), max_len=260) for l in body if l.strip().startswith(("- ", "* "))]
                first = clean_bullets[0] if clean_bullets else md_to_text(body[0] if body else "", max_len=120)
                title = (first[:36] + "…") if len(first) > 40 else first
                link = first_md_url(joined)
                summary = "；".join(x for x in clean_bullets[:4] if x) or md_to_text(joined, max_len=600)
            if len(title) > 110:
                title = title[:108] + "…"
            if title:
                items.append({"title": title, "summary": summary or title, "content": md_to_text(joined, max_len=8000, keep_newlines=True),
                              "url": link or canonical, "published_at": pub_iso})
            if len(items) >= limit:
                break
        return items

    # subheading（月日期 + ### 标题，如 Kimi）/ bold_title（日期行 + 普通标题段 + 列表，如智谱）
    cur_date = ""
    cur_title = ""
    cur_lines: list[str] = []

    def flush() -> None:
        nonlocal cur_title, cur_lines
        if not cur_date or not cur_title:
            cur_title = ""
            cur_lines = []
            return
        body = [l for l in cur_lines if l.strip()]
        joined_all = "\n".join(body)
        # 摘要里去掉纯徽章/跳转链接行（如 💬 [**GLM-5.4**](...)），但保留其链接作为原文地址
        body_sum = [l for l in body if not re.fullmatch(r"[^A-Za-z\u4e00-\u9fff0-9]*\[[^\]]+\]\([^)]+\)\s*", l.strip())] or body
        summary = _clean_md_lines(body_sum) or cur_title
        link = first_md_url(joined_all) or canonical
        pub_iso, _ = parse_datetime(cur_date)
        items.append({"title": cur_title, "summary": summary, "url": link, "published_at": pub_iso,
                      "content": md_to_text(joined_all, max_len=8000, keep_newlines=True), "_markdown_text": True})
        cur_title = ""
        cur_lines = []

    for ln in t.splitlines():
        s = ln.strip()
        md = _MD_ESCAPED_LINE.match(s)
        if md:
            flush()
            cur_date = re.sub(r"\s+", "", md.group(1))
            continue
        if re.match(r"^##\s+\d{4}\s*年\s*\d{1,2}\s*月", s):
            flush()
            cur_date = re.sub(r"^##\s+|\s+", "", s)
            continue
        ms = _MD_SUBHEADING.match(s)
        if ms:
            if mode == "bold_title" and cur_title:
                flush()
            elif mode == "bold_title":
                continue  # 智谱正文里嵌入的小标题，忽略
            flush()
            cur_title = md_to_text(ms.group(1), max_len=180)
            continue
        if re.match(r"^#{1,2}\s+", s):
            continue
        if not cur_date:
            continue
        if mode == "bold_title" and not cur_title:
            # 日期下一行的短文本/链接行是标题
            cand = md_to_text(s.lstrip("#").strip(), max_len=160)
            if not cand or s.startswith((">", "!")) or (s.startswith("-") or s.startswith("*")):
                continue
            # 形如 👀 [**GLM-5.3-Flash**](url) 的链接行
            cur_title = cand[:80]
            continue
        if cur_title:
            cur_lines.append(s)
    flush()
    return items[:limit]


def parse_hf_models(text: str, source_cfg: dict, company_slug: str = "") -> list[dict]:
    arr = json.loads(text)
    if not isinstance(arr, list):
        return []
    limit = int(source_cfg.get("limit") or 15)
    out = []
    for m in arr[:limit]:
        mid = m.get("modelId") or m.get("id")
        if not mid:
            continue
        created = m.get("createdAt") or m.get("lastModified") or ""
        pipe = m.get("pipeline_tag") or ""
        likes = m.get("likes")
        dl = m.get("downloads")
        tags = [t for t in (m.get("tags") or []) if isinstance(t, str) and ":" not in t and len(t) < 24][:5]
        if pipe:
            tags = [pipe] + [t for t in tags if t != pipe]
        meta_bits = []
        if pipe:
            meta_bits.append(f"任务类型 {pipe}")
        cd = m.get("cardData") or {}
        lic = cd.get("license") or next((t[8:] for t in (m.get("tags") or []) if t.startswith("license:")), "")
        if lic:
            meta_bits.append(f"许可证 {lic}")
        if isinstance(likes, int):
            meta_bits.append(f"{likes} 点赞")
        if isinstance(dl, int):
            meta_bits.append(f"{dl:,} 次下载")
        summary = f"在 Hugging Face 发布的模型权重 {mid}" + (("（" + " · ".join(meta_bits) + "）") if meta_bits else "")
        out.append({
            "title": f"{mid} 模型权重发布",
            "summary": summary,
            "url": f"https://huggingface.co/{mid}",
            "published_at": created,
            "tags": tags,
            "category": "open_source",
            "raw": {"modelId": mid, "likes": likes, "downloads": dl, "lastModified": m.get("lastModified")},
        })
    return out



def parse_html_list(text: str, source_cfg: dict, page_url: str = "") -> list[dict]:
    clean = _SCRIPT_RE.sub(" ", text)
    root = scrape.parse_html(clean)
    selector = source_cfg.get("selector") or "a"
    link_filter = source_cfg.get("link_filter") or []
    text_include = [k.lower() for k in (source_cfg.get("text_include") or []) if k]
    limit = max(1, min(60, int(source_cfg.get("limit") or 15)))
    seen: set[str] = set()
    out: list[dict] = []
    for el in scrape.select(root, selector):
        href = (el.attrs.get("href") or "").strip()
        if href.startswith("/"):
            p = urllib.parse.urlsplit(page_url)
            href = urllib.parse.urlunsplit((p.scheme, p.netloc, href, "", ""))
        cu = canonical_url(href)
        if not cu or cu in seen:
            continue
        if link_filter and not any(f in cu for f in link_filter):
            continue
        raw_text = el.text()
        if len(raw_text) < 12:
            continue
        if text_include and not any(k in raw_text.lower() for k in text_include):
            continue
        dm = re.search(r"(20\d{2})[./-](\d{1,2})[./-](\d{1,2})", raw_text)
        pub = f"{dm.group(1)}-{int(dm.group(2)):02d}-{int(dm.group(3)):02d}" if dm else ""
        title = ""
        for hs in ("h3", "h2", "h4", "h1"):
            hs_nodes = scrape.select(el, hs)
            for hn in hs_nodes:
                ht = hn.text().strip()
                if len(ht) >= 4:
                    title = ht
                    break
            if title:
                break
        if not title:
            title = re.sub(r"\s*产品快讯\s*20\d{2}.*$", "", raw_text)
            title = title[:60].strip("；， ")
        summary = strip_html_text(raw_text)
        if title and title in summary:
            summary = summary.replace(title, "", 1).strip()
        summary = re.sub(r"\s*产品快讯\s*20\d{2}[./-]\d{1,2}[./-]\d{1,2}\s*$", "", summary)
        if dm:
            summary = re.sub(r"\s*20\d{2}[./-]\d{1,2}[./-]\d{1,2}\s*$", "", summary).strip()
        seen.add(cu)
        out.append({"title": title, "summary": summary[:800] or title, "url": cu, "published_at": pub})
        if len(out) >= limit:
            break
    return out


def _passes_keywords(rec: dict, source_cfg: dict) -> bool:
    hay = (rec.get("title", "") + " " + rec.get("summary", "")).lower()
    kws = [str(k).lower() for k in (source_cfg.get("keywords") or []) if k]
    excl = [str(k).lower() for k in (source_cfg.get("exclude_keywords") or []) if k]
    if excl and any(k in hay for k in excl):
        return False
    if kws and not any(k in hay for k in kws):
        return False
    return True


def sync_source(source_ref: str, timeout: float = 30) -> dict:
    ensure_schema()
    with _db() as conn:
        r = None
        if source_ref.startswith("src_"):
            r = conn.execute("SELECT * FROM intel_sources WHERE id=?", (source_ref,)).fetchone()
        if not r:
            r = conn.execute("SELECT * FROM intel_sources WHERE name=?", (source_ref,)).fetchone()
        if not r:
            raise IntelError(f"数据源不存在: {source_ref}")
        src = _source_out(r)
    started = time.time()
    sid, sname = src["id"], src["name"]
    try:
        kind = src["kind"]
        cfg_src = {**src["config"], "url": src["url"]}
        text = fetch_url(src["url"], timeout=timeout)
        if kind in ("rss", "atom"):
            recs = parse_rss(text, max_items=int(cfg_src.get("limit") or 30))
        elif kind == "sitemap":
            recs = parse_sitemap_items(text, cfg_src, timeout=timeout)
        elif kind == "markdown":
            recs = parse_markdown_changelog(text, cfg_src)
        elif kind == "hf_models":
            recs = parse_hf_models(text, cfg_src, src["company_slug"])
        elif kind == "html":
            recs = parse_html_list(text, cfg_src, page_url=src["url"])
        else:
            raise IntelError(f"不支持的数据源类型: {kind}")
        recs = [rec for rec in recs if _passes_keywords(rec, cfg_src) and rec.get("title")]
        rep = upsert_items(
            recs,
            default_company=src["company_slug"],
            default_category=src["category"],
            default_source=sname,
            source_id=sid,
            source_kind=kind,
            origin="sync",
        )
        with _db() as conn:
            conn.execute(
                "UPDATE intel_sources SET last_sync_at=?, last_status='ok', last_error='', last_new=? WHERE id=?",
                (time.time(), rep["inserted"], sid),
            )
            conn.execute(
                "INSERT INTO intel_sync_logs(source_id,source_name,status,added,updated,duplicates,error,started_at,finished_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (sid, sname, "ok", rep["inserted"], rep["updated"], rep["duplicates"], "", started, time.time()),
            )
        return {"source_id": sid, "name": sname, "ok": True, "fetched": len(recs), **rep}
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {str(e)[:300]}"
        with _db() as conn:
            conn.execute(
                "UPDATE intel_sources SET last_sync_at=?, last_status='error', last_error=? WHERE id=?",
                (time.time(), err, sid),
            )
            conn.execute(
                "INSERT INTO intel_sync_logs(source_id,source_name,status,added,error,started_at,finished_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (sid, sname, "error", 0, err, started, time.time()),
            )
        return {"source_id": sid, "name": sname, "ok": False, "error": err, "inserted": 0}


_SYNC_LOCK = threading.Lock()
_sync_running: dict[str, Any] = {"running": False, "started_at": 0, "finished_at": 0, "results": []}


def sync_running_state() -> dict:
    return dict(_sync_running)


def sync_sources(source_ids: list[str] | None = None, *, include_disabled: bool = False,
                 timeout: float = 25, max_workers: int = 4) -> dict:
    """同步数据源（同步执行，单源失败不影响其它源）。"""
    if not _SYNC_LOCK.acquire(blocking=False):
        return {"ok": False, "busy": True, "error": "已有同步任务正在运行", "state": sync_running_state()}
    _sync_running.update({"running": True, "started_at": time.time(), "results": []})
    try:
        sources = list_sources(include_disabled=include_disabled)
        if source_ids:
            want = set(source_ids)
            targets = [s for s in sources if s["id"] in want or s["name"] in want]
        elif include_disabled:
            targets = sources
        else:
            targets = [s for s in sources if s["enabled"]]
        results: list[dict] = []
        with ThreadPoolExecutor(max_workers=max(1, min(8, int(max_workers)))) as ex:
            futs = [ex.submit(sync_source, s["id"], timeout) for s in targets]
            for f in futs:
                try:
                    results.append(f.result())
                except Exception as e:  # noqa: BLE001
                    results.append({"ok": False, "name": s["name"], "source_id": s["id"], "error": str(e)})
        _sync_running["results"] = results
        return {
            "ok": True,
            "sources": len(targets),
            "succeeded": sum(1 for r in results if r.get("ok")),
            "failed": sum(1 for r in results if not r.get("ok")),
            "inserted": sum(int(r.get("inserted") or 0) for r in results),
            "updated": sum(int(r.get("updated") or 0) for r in results),
            "duplicates": sum(int(r.get("duplicates") or 0) for r in results),
            "results": results,
        }
    finally:
        _sync_running["running"] = False
        _sync_running["finished_at"] = time.time()
        _SYNC_LOCK.release()


def sync_sources_async(source_ids: list[str] | None = None) -> dict:
    if _sync_running["running"]:
        return {"ok": True, "started": False, "busy": True}
    def _run() -> None:
        try:
            sync_sources(source_ids)
        except Exception as e:  # noqa: BLE001
            print(f"[intel] 后台同步异常: {e}", flush=True)
    threading.Thread(target=_run, daemon=True).start()
    return {"ok": True, "started": True}


# ---------------- 与数据分发总线打通 ----------------

def intel_datasets() -> set[str]:
    raw = os.environ.get("OMNI_INTEL_DATASETS") or "ai.news,ai.announcements"
    return {d.strip() for d in raw.split(",") if d.strip()}


def mirror_from_feed(dataset: str, records: list[dict], source: str = "") -> dict | None:
    """供 feed.ingest_envelope 调用：命中目标数据集时把已接受的记录镜像进资讯库。"""
    if dataset not in intel_datasets():
        return None
    if not records:
        return None
    try:
        ensure_schema()
        return upsert_items(records, default_source=source, origin="feed")
    except Exception as e:  # noqa: BLE001
        print(f"[intel] 镜像分发数据失败（不影响主入库）: {e}", flush=True)
        return {"ok": False, "error": str(e)}

def save_source(data: dict) -> dict:
    ensure_schema()
    if not isinstance(data, dict):
        raise IntelError("数据源配置须为对象")
    kind = str(data.get("kind") or "rss").strip()
    if kind not in ("rss", "sitemap", "markdown", "hf_models", "html"):
        raise IntelError(f"不支持的数据源类型: {kind}（支持 rss / sitemap / markdown / hf_models / html）")
    name = str(data.get("name") or "").strip()[:80]
    if not name:
        raise IntelError("数据源名称不能为空")
    url = str(data.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        raise IntelError("url 须为 http(s) 链接")
    category = str(data.get("category") or "").strip()
    if category and category not in CATEGORY_KEYS:
        raise IntelError(f"非法分类: {category}")
    comp = str(data.get("company_slug") or "").strip()
    cfg_obj = data.get("config") if isinstance(data.get("config"), dict) else {}
    enabled = 1 if data.get("enabled", True) else 0
    sid = str(data.get("id") or "").strip() or "src_" + uuid.uuid4().hex[:10]
    with _db() as conn:
        exist = conn.execute("SELECT * FROM intel_sources WHERE id=?", (sid,)).fetchone()
        vals = (
            sid, name, comp, kind, url, enabled, category, json.dumps(cfg_obj, ensure_ascii=False),
            str(data.get("note") or "")[:300],
            exist["last_sync_at"] if exist else None,
            exist["last_status"] if exist else "",
            exist["last_error"] if exist else "",
            int(exist["last_new"]) if exist else 0,
            float(exist["created_at"]) if exist else time.time(),
        )
        conn.execute(
            "INSERT INTO intel_sources"
            "(id,name,company_slug,kind,url,enabled,category,config,note,last_sync_at,last_status,last_error,last_new,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET name=excluded.name, company_slug=excluded.company_slug,"
            " kind=excluded.kind, url=excluded.url, enabled=excluded.enabled, category=excluded.category,"
            " config=excluded.config, note=excluded.note",
            vals,
        )
    return {"ok": True, "id": sid}


def delete_source(source_id: str) -> bool:
    ensure_schema()
    with _db() as conn:
        cur = conn.execute("DELETE FROM intel_sources WHERE id=?", (source_id,))
        return cur.rowcount > 0


# ---------------- 每日简报与定时调度 ----------------

_DIGEST_DDL = """
CREATE TABLE IF NOT EXISTS intel_digests(
    digest_date TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL,
    window_start_ts REAL NOT NULL,
    window_end_ts REAL NOT NULL,
    markdown TEXT NOT NULL,
    generator TEXT NOT NULL DEFAULT 'rule',
    status TEXT NOT NULL DEFAULT 'rule',
    error TEXT NOT NULL DEFAULT '',
    stats TEXT NOT NULL DEFAULT '{}',
    item_ids TEXT NOT NULL DEFAULT '[]',
    triggered_by TEXT NOT NULL DEFAULT 'schedule',
    omni_task_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_intel_digests_updated ON intel_digests(updated_at DESC);
CREATE TABLE IF NOT EXISTS intel_kv(
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""

_DIGEST_SCHEMA_DONE: set[str] = set()
_DIGEST_LOCK = threading.Lock()
_SCHEDULER_LOCK = threading.Lock()
_SCHEDULER_STARTED: dict[str, bool] = {}
_DAILY_STATE: dict[str, Any] = {"running_job": False, "started_at": 0, "finished_at": 0,
                                "last_date": "", "last_result": None, "last_error": ""}


def _ensure_digest_schema() -> None:
    p = str(db_path().resolve())
    if p in _DIGEST_SCHEMA_DONE:
        return
    with _db() as conn:
        conn.executescript(_DIGEST_DDL)
    _DIGEST_SCHEMA_DONE.add(p)


def _kv_get(key: str, default: str = "") -> str:
    _ensure_digest_schema()
    with _db() as conn:
        r = conn.execute("SELECT v FROM intel_kv WHERE k=?", (key,)).fetchone()
    return r["v"] if r else default


def _kv_set(key: str, value: str) -> None:
    _ensure_digest_schema()
    with _db() as conn:
        conn.execute(
            "INSERT INTO intel_kv(k,v,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(k) DO UPDATE SET v=excluded.v, updated_at=excluded.updated_at",
            (key, value, time.time()),
        )


def daily_enabled() -> bool:
    return (os.environ.get("OMNI_INTEL_DAILY_ENABLED") or "0").strip().lower() in ("1", "true", "on", "yes")


def daily_time_str() -> str:
    raw = (os.environ.get("OMNI_INTEL_DAILY_TIME") or "07:00").strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", raw)
    if not m:
        return "07:00"
    h, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= h <= 23 and 0 <= mm <= 59):
        return "07:00"
    return f"{h:02d}:{mm:02d}"


def parse_hhmm(hhmm: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", (hhmm or "").strip())
    if not m:
        return 7, 0
    h, mm = int(m.group(1)), int(m.group(2))
    if 0 <= h <= 23 and 0 <= mm <= 59:
        return h, mm
    return 7, 0


def schedule_ts_for_date(date_str: str, hhmm: str | None = None) -> float:
    h, mm = parse_hhmm(hhmm or daily_time_str())
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    return datetime(dt.year, dt.month, dt.day, h, mm, tzinfo=LOCAL_TZ).timestamp()


def due_auto_digest(now_ts: float, hhmm: str, last_auto_date: str) -> str | None:
    """纯函数：若当前已过当天计划时刻且今天尚未自动执行过，返回应生成的日期（支持重启补跑）。"""
    dt = datetime.fromtimestamp(now_ts, tz=LOCAL_TZ)
    today = dt.strftime("%Y-%m-%d")
    sched_ts = schedule_ts_for_date(today, hhmm)
    if now_ts >= sched_ts and last_auto_date != today:
        return today
    return None


def daily_status() -> dict:
    hhmm = daily_time_str()
    now = time.time()
    today = datetime.fromtimestamp(now, tz=LOCAL_TZ).strftime("%Y-%m-%d")
    sched_today = schedule_ts_for_date(today, hhmm)
    next_ts = sched_today if now < sched_today else schedule_ts_for_date(
        (datetime.fromtimestamp(now, tz=LOCAL_TZ) + timedelta(days=1)).strftime("%Y-%m-%d"), hhmm
    )
    return {
        "ok": True,
        "enabled": daily_enabled(),
        "daily_time": hhmm,
        "timezone": "UTC+8",
        "next_run_at": next_ts,
        "next_run_iso": datetime.fromtimestamp(next_ts, tz=LOCAL_TZ).isoformat(timespec="seconds"),
        "last_auto_date": _kv_get("last_auto_digest_date", ""),
        "generating": bool(_DAILY_STATE["running_job"]),
        "job": {
            "running": bool(_DAILY_STATE["running_job"]),
            "started_at": _DAILY_STATE["started_at"],
            "finished_at": _DAILY_STATE["finished_at"],
            "last_date": _DAILY_STATE["last_date"],
            "last_error": _DAILY_STATE["last_error"],
            "result_summary": _DAILY_STATE["last_result"],
        },
    }


def _digest_out(row: sqlite3.Row, with_markdown: bool = True) -> dict:
    d = dict(row)
    try:
        d["stats"] = json.loads(d.get("stats") or "{}")
    except Exception:  # noqa: BLE001
        d["stats"] = {}
    try:
        d["item_ids"] = json.loads(d.get("item_ids") or "[]")
    except Exception:  # noqa: BLE001
        d["item_ids"] = []
    if not with_markdown:
        md = d.get("markdown") or ""
        d["excerpt"] = re.sub(r"[#*`>\[\]()]", "", md)[:200].strip()
        d.pop("markdown", None)
    return d


def list_digests(limit: int = 14, *, with_markdown: bool = True) -> list[dict]:
    _ensure_digest_schema()
    lim = max(1, min(100, int(limit or 14)))
    with _db() as conn:
        rows = conn.execute("SELECT * FROM intel_digests ORDER BY digest_date DESC LIMIT ?", (lim,)).fetchall()
    return [_digest_out(r, with_markdown=with_markdown) for r in rows]


def get_digest(date_str: str) -> dict | None:
    _ensure_digest_schema()
    with _db() as conn:
        r = conn.execute("SELECT * FROM intel_digests WHERE digest_date=?", (date_str,)).fetchone()
    return _digest_out(r) if r else None


def get_latest_digest() -> dict | None:
    items = list_digests(1)
    return items[0] if items else None


def collect_digest_items(start_ts: float, end_ts: float, *, limit: int = 120) -> tuple[list[dict], int]:
    """返回 (素材列表, 窗口内新发布总数)。

    - 窗口内新发：published_ts 落在半开区间 [start_ts, end_ts)（相邻两天 7 点互不重叠）。
    - 当窗口内新发不足 8 条（周末/节假日空窗）时，补充近 7 天精选条目并打上 _in_window=False 标记，
      由简报正文单独归入「近期重点回顾」小节，绝不混作今日新发。
    """
    ensure_schema()
    lim = max(1, min(300, int(limit)))
    with _db() as conn:
        frows = conn.execute(
            "SELECT * FROM intel_items WHERE published_ts >= ? AND published_ts < ? "
            "ORDER BY published_ts DESC, discovered_at DESC LIMIT ?",
            (start_ts, end_ts, lim),
        ).fetchall()
        pub_total = int(conn.execute(
            "SELECT COUNT(*) FROM intel_items WHERE published_ts >= ? AND published_ts < ?",
            (start_ts, end_ts),
        ).fetchone()[0])
        fresh = []
        for r in frows:
            d = _item_out(r)
            d["_in_window"] = True
            fresh.append(d)
        supp: list[dict] = []
        if len(fresh) < 8:
            seen = {x["id"] for x in fresh}
            low = end_ts - 7 * 86400
            srows = conn.execute(
                "SELECT * FROM intel_items WHERE published_ts >= ? AND published_ts < ? "
                "ORDER BY is_featured DESC, published_ts DESC LIMIT 160",
                (low, end_ts),
            ).fetchall()
            for r in srows:
                if r["id"] in seen:
                    continue
                d = _item_out(r)
                d["_in_window"] = False
                supp.append(d)
                seen.add(r["id"])
                if len(supp) >= 40:
                    break
    return fresh + supp, pub_total


def _digest_stats(items: list[dict], pub_total: int) -> dict:
    fresh = [x for x in items if x.get("_in_window")]
    supp = [x for x in items if not x.get("_in_window")]
    by_cat: dict[str, int] = {}
    comps_fresh: set[str] = set()
    comps_all: set[str] = set()
    official = 0
    for it in items:
        comps_all.add(it.get("company_slug") or "other")
        if it.get("_in_window"):
            c = it.get("category") or "other"
            by_cat[c] = by_cat.get(c, 0) + 1
            comps_fresh.add(it.get("company_slug") or "other")
            if it.get("is_official"):
                official += 1
    cats_sorted = sorted(by_cat.items(), key=lambda kv: -kv[1])
    return {
        "sampled": len(items),
        "published_in_window": int(pub_total),
        "fresh_sampled": len(fresh),
        "supplement_count": len(supp),
        "companies": len(comps_fresh) if pub_total else len(comps_all),
        "companies_all": len(comps_all),
        "official": official,
        "by_category": {k: v for k, v in cats_sorted},
    }


def _md_link(title: str, url: str) -> str:
    t = (title or "").replace("[", "").replace("]", "").replace("\n", " ").strip()
    u = (url or "").strip()
    if u.startswith(("http://", "https://")) and ")" not in u:
        return f"[{t}]({u})"
    return t


def _priority_key(it: dict) -> tuple:
    prio = {"model": 0, "announcement": 1, "open_source": 2, "product": 3, "research": 4, "policy": 5, "business": 6, "other": 7}
    return (0 if it.get("is_featured") else 1, prio.get(it.get("category"), 8), -float(it.get("published_ts") or 0))


def _format_item_line(it: dict, *, show_date: bool = True) -> str:
    cm = CATEGORY_LABELS.get(it.get("category") or "", "动态")
    cname = (it.get("company_name") or comp_name_by_slug(it.get("company_slug") or "")).split(" · ")[-1]
    ts_v = float(it.get("published_ts") or 0)
    dt_s = datetime.fromtimestamp(ts_v, tz=LOCAL_TZ).strftime("%m-%d %H:%M" if show_date else "%H:%M") if ts_v else ""
    summ = re.sub(r"\s+", " ", (it.get("summary") or "").strip())
    ttl = it.get("title") or ""
    if ttl and summ.startswith(ttl):
        summ = summ[len(ttl):].strip("：: ")
    summ = summ[:110].rstrip("；，。 ") + ("…" if len(summ) > 110 else "")
    link = _md_link(ttl or "未命名", it.get("url") or "")
    meta = " · ".join(x for x in (cname, cm, dt_s if show_date else "") if x)
    body = f"- {link}（{meta}）" + (f"：{summ}" if summ and summ != ttl else "")
    return body


def _pick_top(items: list[dict], n: int) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for it in sorted(items, key=_priority_key):
        k = (it.get("title") or "")[:24]
        if k in seen:
            continue
        seen.add(k)
        out.append(it)
        if len(out) >= n:
            break
    return out


def build_rule_digest(items: list[dict], stats: dict, digest_date: str, win_start_iso: str,
                      win_end_iso: str, *, pub_total: int) -> str:
    """零模型依赖的结构化中文简报（严格区分窗口内新发与近 7 天补充回顾）。"""
    fresh = [x for x in items if x.get("_in_window")]
    supp = [x for x in items if not x.get("_in_window")]
    by_cat = stats.get("by_category") or {}
    n = int(pub_total or 0)
    lines: list[str] = []
    lines.append(f"统计窗口：`{win_start_iso[:16].replace('T', ' ')}` ～ `{win_end_iso[:16].replace('T', ' ')}`（北京时间，半开区间）")
    lines.append("")
    lines.append("## 一、今日速览")
    lines.append("")
    if n > 0:
        top_cat_txt = "、".join(f"{CATEGORY_LABELS.get(k, k)} {v} 条" for k, v in list(by_cat.items())[:4])
        lines.append(
            f"过去 24 小时各官方监测源共新发布 **{n}** 条动向，来自 **{stats.get('companies', 0)}** 家公司"
            f"（官方来源 {stats.get('official', 0)} 条）。结构分布：{top_cat_txt or '综合动态'}。"
        )
    else:
        lines.append("过去 24 小时各官方监测源暂无新发布公告或模型上线（节假日/周末静默期属正常现象）。以下为你整理近 7 天各公司重要动向回顾。")
    top_comps: dict[str, int] = {}
    for it in items:
        nm = (it.get("company_name") or "").split(" · ")[-1]
        top_comps[nm] = top_comps.get(nm, 0) + 1
    if top_comps and supp:
        tc = sorted(top_comps.items(), key=lambda x: -x[1])[:6]
        lines.append("- 素材覆盖活跃公司：" + "、".join(f"{k}（{v} 条）" for k, v in tc))

    if fresh:
        lines += ["", "## 二、今日头条（窗口内新发精选）", ""]
        for it in _pick_top(fresh, 6):
            lines.append(_format_item_line(it, show_date=True))

        anns = [it for it in fresh if it.get("category") == "announcement"]
        lines += ["", "## 三、官方公告与重要通知", ""]
        if anns:
            for it in anns[:6]:
                lines.append(_format_item_line(it))
        else:
            lines.append("本窗口内官方源无新公告发布。")

        picked_set = {id(x) for x in _pick_top(fresh, 6)}
        models = [it for it in fresh if it.get("category") in ("model", "open_source") and id(it) not in picked_set]
        lines += ["", "## 四、模型发布与开源生态", ""]
        if models:
            for it in models[:10]:
                lines.append(_format_item_line(it))
        else:
            has_m = [it for it in fresh if it.get("category") in ("model", "open_source")]
            lines.append("相关模型/开源要点已在上方「今日头条」中列出。" if has_m else "窗口内暂无新增模型发布或开源条目。")

        others = [it for it in fresh if it.get("category") in ("product", "research", "business", "policy") and id(it) not in picked_set][:10]
        if others:
            lines += ["", "## 五、产品、研究与其他动态", ""]
            for it in others:
                lines.append(_format_item_line(it))

    if supp:
        lines += ["", "## 六、近期重点回顾（近 7 天补充）" if fresh else "## 二、近期重点回顾（近 7 天精选）", ""]
        lines.append(f"*窗口内新发仅 {n} 条，以下为窗口结束前 7 天内各公司值得关注的动态（括号内为实际发布时间），供衔接阅读：*")
        lines.append("")
        for it in _pick_top(supp, 14):
            lines.append(_format_item_line(it, show_date=True))

    if not items:
        lines += ["", "本窗口及近 7 天内暂未检索到条目，可在登录后点击「同步数据源」或检查官方源连通性。"]

    lines += ["", "---", "> 本简报由 omni AI Pulse 内置汇总引擎自动生成，素材来自各公司官方 RSS、官方文档与官方社区。"]
    return "\n".join(lines)


def comp_name_by_slug(slug: str) -> str:
    c = _company_map().get(slug)
    return (c.get("name_zh") or c.get("name")) if c else slug


def _candidate_user_ids() -> list[int | None]:
    env_uid = (os.environ.get("OMNI_INTEL_LLM_USER_ID") or "").strip()
    if env_uid.isdigit():
        return [int(env_uid)]
    ids: list[int] = []
    try:
        from omni import store
        with store._db() as conn:
            rows = conn.execute("SELECT id FROM users ORDER BY COALESCE(is_admin,0) DESC, id ASC").fetchall()
            ids = [int(r["id"]) for r in rows]
    except Exception:  # noqa: BLE001
        ids = []
    out: list[int | None] = list(ids)
    out.append(None)  # 最后回退到 api_key_env / api_key_file
    return out


def _build_llm_digest(items: list[dict], stats: dict, digest_date: str, win_start_iso: str, win_end_iso: str) -> tuple[str, str]:
    from omni import providers
    mat_lines: list[str] = []
    for i, it in enumerate(items[:70], 1):
        summ = re.sub(r"\s+", " ", (it.get("summary") or "").strip())[:180]
        mat_lines.append(
            f"{i}. [{it.get('company_name')}] ({CATEGORY_LABELS.get(it.get('category') or '', it.get('category'))}) "
            f"{(it.get('published_at') or '')[:16].replace('T', ' ')} | {it.get('title')} | {it.get('url') or '无链接'}"
            + (f" | 摘要：{summ}" if summ else "")
        )
    win_txt = f"{win_start_iso[:16].replace('T', ' ')} 至 {win_end_iso[:16].replace('T', ' ')}"
    system_prompt = (
        "你是 omni 的首席 AI 行业分析师，负责每天早 7 点为团队撰写《AI 公司动向与公告早报》。\n"
        "要求：\n"
        "1. 只基于用户提供的素材写作，严禁编造素材中没有的产品参数、价格、发布日期或公司动作；信息不足时如实概括。\n"
        "2. 用精炼、有判断力的中文输出 Markdown，总长度控制在 900～1300 字，不要输出任何 HTML 标签。\n"
        "2.1 严格区分素材标记：[窗口内新发] 才是过去 24 小时真正的新发布；[近7天补充回顾] 是几天前的旧闻，只能放在「模型与开源」或「产品与官方公告」中作为近期回顾补充（必须注明实际日期，如 12-29），绝不能写成今天刚发布。若窗口内新发为 0，需在「今日一句话」或「今日头条」中如实说明当前处于行业静默/假期空窗。\n"
        "3. 严格使用以下二级标题结构：\n"
        "## 今日一句话\n（80 字以内的一句话总评今日行业主线）\n"
        "## 今日头条\n（3～5 条最重要的模型发布或官方公告，每条格式：- **[标题](原文URL)**：一句话点评其意义）\n"
        "## 模型与开源\n（要点列表，每条带关键能力与链接）\n"
        "## 产品与官方公告\n（产品动态、平台变更、公告与监管要点，无重要公告时写明即可）\n"
        "## 趋势观察\n（2～3 句话，从今天的动向中提炼行业信号）\n"
        "4. 链接必须逐字使用素材中给出的 URL（形如 [标题](https://...)），不要自己拼造新链接；没有链接的条目不要硬加链接。"
    )
    user_prompt = (
        f"简报日期：{digest_date}（北京时间早报）\n统计窗口：{win_txt}（过去约 24 小时）\n"
        f"素材统计：窗口内新发布 {stats.get('published_in_window')} 条，汇总样本 {len(items)} 条，覆盖 {stats.get('companies')} 家公司。\n"
        f"以下是本窗口内的候选素材（共 {min(len(items), 70)} 条）：\n" + "\n".join(mat_lines)
    )
    messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}]
    last_err: Exception | None = None
    override_model = (os.environ.get("OMNI_INTEL_LLM_MODEL") or "").strip()
    for uid in _candidate_user_ids():
        try:
            reg = cfg.load_registry(user_id=uid)
        except Exception as e:  # noqa: BLE001
            last_err = e
            continue
        pref_tier = (os.environ.get("OMNI_INTEL_LLM_TIER") or "weak").strip()
        cand_tiers = [pref_tier] + [t for t in reg.tiers.keys() if t != pref_tier]
        for tname in cand_tiers:
            if tname not in reg.tiers:
                continue
            spec = reg.tiers[tname]
            if not cfg.provider_key_available(reg, spec.provider, uid):
                continue
            reg_local = cfg.load_registry(user_id=uid)
            if override_model:
                import copy
                sp = copy.copy(reg_local.tiers[tname])
                sp.model = override_model
                reg_local.tiers[tname] = sp
            try:
                res = providers.chat(
                    reg_local, tname, messages, temperature=0.3, max_tokens=2400,
                    enable_thinking=False, timeout=90.0, retries=1,
                )
                txt = (res.text or "").strip()
                if len(txt) >= 120:
                    return txt, f"llm:{res.model or spec.ref}"
                last_err = providers.ProviderError("模型返回内容过短")
            except Exception as e:  # noqa: BLE001
                last_err = e
                continue
    if last_err is not None:
        raise last_err
    raise RuntimeError("NO_LLM_KEY")


def _sync_digest_to_omni(digest_date: str, title: str, full_md: str, existing_task_id: str = "") -> str:
    """把简报作为已完成任务 + Markdown 产物写进 omni 主库（用户可在 /omni 任务列表查看）。"""
    if (os.environ.get("OMNI_INTEL_MIRROR_OMNI_TASK") or "1").strip().lower() in ("0", "false", "off"):
        return existing_task_id or ""
    from omni import store
    store.init_db()
    uid_row = None
    try:
        uids = _candidate_user_ids()
        uid = next((u for u in uids if u is not None), 0) or 0
    except Exception:  # noqa: BLE001
        uid = 0
    task_id = existing_task_id or f"digest_{digest_date.replace('-', '')}_{uuid.uuid4().hex[:6]}"
    try:
        exist = store.get_task(task_id)
    except Exception:  # noqa: BLE001
        exist = None
    if not exist:
        store.create_task(
            task_id, requirement=f"[每日简报] {title}", fingerprint=f"intel-digest-{digest_date}",
            dial="weak", budget_tokens=0, dispatch="rule", pattern="intel_daily_digest", agents=1, user_id=uid,
        )
    aid = store.put_asset(
        full_md, type="text", source="intel_daily_digest", state="已生成", task_id=task_id,
        meta={"title": title, "filename": f"AI-Digest-{digest_date}.md", "media_type": "text/markdown"}, user_id=uid,
    )
    store.finish_task(task_id, status="done", rounds=1, best_score=None, artifact_asset=aid)
    return task_id


def generate_digest(
    date_str: str = "",
    *,
    sync: bool = False,
    triggered_by: str = "manual",
    use_llm: bool | None = None,
    window_end_ts: float | None = None,
) -> dict:
    """生成（或覆盖更新）某日简报。定时模式窗口精确为当日 07:00 往前 24 小时。"""
    if not _DIGEST_LOCK.acquire(blocking=False):
        raise IntelError("简报生成任务正在运行中，请稍候")
    _DAILY_STATE["running_job"] = True
    _DAILY_STATE["started_at"] = time.time()
    _DAILY_STATE["last_error"] = ""
    _DAILY_STATE["last_date"] = date_str or datetime.now(tz=LOCAL_TZ).strftime("%Y-%m-%d")
    try:
        today_now = datetime.now(tz=LOCAL_TZ).strftime("%Y-%m-%d")
        dstr = (date_str or today_now).strip()
        try:
            datetime.strptime(dstr, "%Y-%m-%d")
        except ValueError:
            raise IntelError(f"日期格式须为 YYYY-MM-DD: {dstr}")

        hours = 24.0
        env_h = (os.environ.get("OMNI_INTEL_DIGEST_HOURS") or "").strip()
        if env_h:
            try:
                hours = max(1.0, min(168.0, float(env_h)))
            except ValueError:
                hours = 24.0

        end_ts = float(window_end_ts) if window_end_ts else (
            schedule_ts_for_date(dstr) if (dstr != today_now or triggered_by == "schedule") else time.time()
        )
        start_ts = end_ts - hours * 3600
        win_start_iso = datetime.fromtimestamp(start_ts, tz=LOCAL_TZ).isoformat(timespec="seconds")
        win_end_iso = datetime.fromtimestamp(end_ts, tz=LOCAL_TZ).isoformat(timespec="seconds")
        title = f"{dstr} AI 公司动向与公告简报"

        if sync:
            try:
                sync_sources(timeout=20)
            except Exception as e:  # noqa: BLE001
                print(f"[intel] 简报前置同步部分失败（继续用已有数据生成）: {e}", flush=True)

        items, pub_total = collect_digest_items(start_ts, end_ts)
        stats = _digest_stats(items, int(pub_total))

        generator = "rule"
        status = "rule"
        err_msg = ""
        md_body = ""
        want_llm = use_llm if use_llm is not None else True
        if want_llm and items:
            try:
                md_body, generator = _build_llm_digest(items, stats, dstr, win_start_iso, win_end_iso)
                status = "ok"
            except Exception as e:  # noqa: BLE001
                msg = str(e)
                err_msg = "" if msg == "NO_LLM_KEY" else f"{type(e).__name__}: {msg[:240]}"
                status = "fallback" if err_msg else "rule"
        if not md_body:
            md_body = build_rule_digest(items, stats, dstr, win_start_iso, win_end_iso, pub_total=int(pub_total))
            generator = generator if generator.startswith("llm:") else "rule"

        header = f"# {title}\n\n"
        footer = (
            f"\n\n*窗口时间：{win_start_iso[:16].replace('T', ' ')} ～ {win_end_iso[:16].replace('T', ' ')}（UTC+8） · "
            f"生成于 {datetime.now(tz=LOCAL_TZ).strftime('%Y-%m-%d %H:%M')}*"
        )
        full_md = header + md_body + footer

        now = time.time()
        prev = get_digest(dstr)
        omni_task_id = prev.get("omni_task_id") if prev else ""
        try:
            omni_task_id = _sync_digest_to_omni(dstr, title, full_md, omni_task_id or "")
        except Exception as e:  # noqa: BLE001
            print(f"[intel] 简报写入 omni 任务列表失败（不影响门户展示）: {e}", flush=True)

        _ensure_digest_schema()
        with _db() as conn:
            conn.execute(
                "INSERT INTO intel_digests(digest_date,title,window_start,window_end,window_start_ts,window_end_ts,"
                "markdown,generator,status,error,stats,item_ids,triggered_by,omni_task_id,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(digest_date) DO UPDATE SET title=excluded.title, window_start=excluded.window_start,"
                " window_end=excluded.window_end, window_start_ts=excluded.window_start_ts,"
                " window_end_ts=excluded.window_end_ts, markdown=excluded.markdown, generator=excluded.generator,"
                " status=excluded.status, error=excluded.error, stats=excluded.stats, item_ids=excluded.item_ids,"
                " triggered_by=excluded.triggered_by, omni_task_id=excluded.omni_task_id, updated_at=excluded.updated_at",
                (dstr, title, win_start_iso, win_end_iso, start_ts, end_ts, full_md, generator, status, err_msg,
                 json.dumps(stats, ensure_ascii=False), json.dumps([x["id"] for x in items], ensure_ascii=False),
                 triggered_by[:24], omni_task_id or "", prev.get("created_at") if prev else now, now),
            )
        out = get_digest(dstr) or {}
        _DAILY_STATE["last_result"] = {"date": dstr, "generator": generator, "status": status,
                                       "items": len(items), "ok": True}
        return out
    except Exception as e:  # noqa: BLE001
        _DAILY_STATE["last_error"] = f"{type(e).__name__}: {str(e)[:200]}"
        raise
    finally:
        _DAILY_STATE["running_job"] = False
        _DAILY_STATE["finished_at"] = time.time()
        _DAILY_STATE["last_date"] = date_str or datetime.now(tz=LOCAL_TZ).strftime("%Y-%m-%d")
        _DIGEST_LOCK.release()


def run_digest_async(*, sync: bool = True, use_llm: bool | None = None, date_str: str = "") -> dict:
    if _DAILY_STATE["running_job"]:
        return {"ok": True, "started": False, "busy": True}

    _DAILY_STATE["running_job"] = True
    _DAILY_STATE["started_at"] = time.time()
    _DAILY_STATE["last_error"] = ""

    def _job() -> None:
        try:
            generate_digest(date_str, sync=sync, triggered_by="api", use_llm=use_llm)
        except Exception as e:  # noqa: BLE001
            _DAILY_STATE["last_error"] = f"{type(e).__name__}: {str(e)[:200]}"
            print(f"[intel] 手动生成简报异常: {e}", flush=True)
        finally:
            _DAILY_STATE["running_job"] = False
            _DAILY_STATE["finished_at"] = time.time()

    threading.Thread(target=_job, daemon=True).start()
    return {"ok": True, "started": True}


def tick_daily_scheduler(now_ts: float | None = None) -> str | None:
    """定时器单次检查：到点且今日未自动执行则执行一次；返回触发的日期或 None。手动生成不影响此标记。"""
    hhmm = daily_time_str()
    now = float(now_ts) if now_ts is not None else time.time()
    due_date = due_auto_digest(now, hhmm, _kv_get("last_auto_digest_date", ""))
    if not due_date:
        return None
    with _SCHEDULER_LOCK:
        if _kv_get("last_auto_digest_date", "") == due_date:
            return None
        _kv_set("last_auto_digest_date", due_date)
    try:
        print(f"[intel] 触发每日定时简报：{due_date}（计划 {hhmm}）", flush=True)
        win_end = schedule_ts_for_date(due_date, hhmm)
        rep = generate_digest(due_date, sync=True, triggered_by="schedule", window_end_ts=win_end)
        print(
            f"[intel] 定时简报已生成：{due_date} generator={rep.get('generator')} "
            f"新发={rep.get('stats', {}).get('published_in_window')} 样本={len(rep.get('item_ids') or [])}",
            flush=True,
        )
        return due_date
    except Exception as e:  # noqa: BLE001
        print(f"[intel] 定时简报生成失败: {type(e).__name__}: {e}", flush=True)
        return None


def start_daily_scheduler() -> bool:
    """启动每日定时简报守护线程（仅当 OMNI_INTEL_DAILY_ENABLED=1 时生效）。不受 collect 调度开关影响。"""
    if not daily_enabled():
        return False
    key = str(db_path().resolve())
    with _SCHEDULER_LOCK:
        if _SCHEDULER_STARTED.get(key):
            return True
        _SCHEDULER_STARTED[key] = True
    hhmm = daily_time_str()
    print(f"[intel] 每日简报定时任务已启用：每天 {hhmm}（北京时间 UTC+8）同步官方源并生成简报", flush=True)

    def _loop() -> None:
        while True:
            try:
                tick_daily_scheduler()
            except Exception as e:  # noqa: BLE001
                print(f"[intel] 定时简报检查异常: {e}", flush=True)
            time.sleep(20)

    threading.Thread(target=_loop, daemon=True, name="intel-daily-digest").start()
    return True
