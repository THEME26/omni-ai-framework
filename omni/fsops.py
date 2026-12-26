"""项目文件与命令工具层：受限路径内的列目录、读、检索、写、补丁、删除与命令执行。

路径基准为仓库根（缺省 cfg.ROOT）。拒绝绝对路径、..、越界符号链接与保留路径
（apikey.txt、.workbuddy、data、.git）。
"""
from __future__ import annotations

import fnmatch
import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from omni import config as cfg

DENY_NAMES = ("apikey.txt", ".workbuddy", "data", ".git")
SKIP_DIRS = {"__pycache__", "node_modules", ".trash"}
BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".pdf", ".zip", ".gz", ".7z",
    ".exe", ".dll", ".so", ".pyc", ".pyo", ".db", ".sqlite", ".woff", ".woff2", ".ttf", ".mp3", ".mp4",
}
MAX_READ_CHARS = 60_000
MAX_READ_BYTES = 400_000
MAX_WRITE_CHARS = 400_000
MAX_GREP_HITS = 80
MAX_GREP_FILES = 3000
MAX_OUTPUT = 8_000
MAX_TIMEOUT = 300.0
TREE_MAX_FILES = 300


class FsError(ValueError):
    """路径越界、受保护、文件不存在或参数非法。"""


def _base(base: Path | str | None = None) -> Path:
    return Path(base if base is not None else cfg.ROOT).resolve()


def _inside(base: Path, target: Path) -> bool:
    b = os.path.normcase(str(base))
    t = os.path.normcase(str(target))
    return t == b or t.startswith(b.rstrip(os.sep) + os.sep)


def _denied(name: str) -> bool:
    low = name.lower()
    return any(low == d.lower() for d in DENY_NAMES)


def _clean(rel: Any, *, allow_empty: bool = False) -> str:
    raw = str(rel or "").replace("\\", "/").strip()
    while raw.startswith("./"):
        raw = raw[2:]
    if raw in ("", "."):
        if allow_empty:
            return ""
        raise FsError("路径为空")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise FsError("须为项目根内的相对路径")
    parts: list[str] = []
    for p in raw.split("/"):
        if p in ("", "."):
            continue
        if p == "..":
            raise FsError("路径不得包含 ..")
        if "\x00" in p or "<" in p or ">" in p or "|" in p or "?" in p or '"' in p or ":" in p or "*" in p:
            raise FsError(f"路径含非法字符: {p}")
        parts.append(p)
    if not parts:
        if allow_empty:
            return ""
        raise FsError("路径为空")
    if _denied(parts[0]):
        raise FsError(f"路径受保护，禁止访问: {parts[0]}")
    for p in parts:
        if p == ".git" or p.lower() == "apikey.txt":
            raise FsError(f"路径受保护，禁止访问: {p}")
    return "/".join(parts)


def resolve(base: Path | str | None, rel: Any, *, allow_empty: bool = False) -> tuple[str, Path]:
    """把相对路径解析到项目根内；越界或受保护即抛 FsError。"""
    b = _base(base)
    clean = _clean(rel, allow_empty=allow_empty)
    target = b / clean if clean else b
    resolved = target.resolve(strict=False)
    if not _inside(b, resolved):
        raise FsError("路径超出项目根")
    return clean, target


def _existing_file(base: Path | str | None, rel: Any) -> tuple[str, Path]:
    clean, path = resolve(base, rel)
    if not path.exists():
        raise FsError(f"文件不存在: {clean}")
    if not path.is_file():
        raise FsError(f"不是文件: {clean}")
    return clean, path


def list_dir(base: Path | str | None = None, rel: Any = "", limit: int = 500) -> dict[str, Any]:
    clean, path = resolve(base, rel, allow_empty=True)
    if not path.exists():
        raise FsError(f"目录不存在: {clean or '.'}")
    if not path.is_dir():
        raise FsError(f"不是目录: {clean or '.'}")
    b = _base(base)
    entries: list[dict[str, Any]] = []
    for child in sorted(path.iterdir(), key=lambda c: (0 if c.is_dir() else 1, c.name.lower())):
        if child.name in SKIP_DIRS or _denied(child.name):
            continue
        try:
            st = child.stat()
        except OSError:
            continue
        is_dir = child.is_dir()
        entries.append(
            {
                "name": child.name,
                "path": str(child.relative_to(b)).replace(os.sep, "/"),
                "type": "dir" if is_dir else "file",
                "size": 0 if is_dir else st.st_size,
            }
        )
    return {"path": clean, "entries": entries[:limit], "truncated": len(entries) > limit}


def tree(base: Path | str | None = None, *, max_files: int = TREE_MAX_FILES, max_chars: int = 8000) -> str:
    """仓库文件清单文本（给模型看的路径与字节数），跳过保留路径与缓存。"""
    b = _base(base)
    rows: list[str] = []
    total = 0
    for dirpath, dirnames, filenames in os.walk(b):
        rel_dir = Path(dirpath).relative_to(b)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in SKIP_DIRS and d != ".git" and not (rel_dir == Path(".") and _denied(d))
        )
        for fn in sorted(filenames):
            if fn.endswith((".pyc", ".pyo")) or (rel_dir == Path(".") and _denied(fn)):
                continue
            p = Path(dirpath) / fn
            rel = str(p.relative_to(b)).replace(os.sep, "/")
            try:
                size = p.stat().st_size
            except OSError:
                continue
            rows.append(f"{rel} ({size})")
            total += len(rel) + 12
            if len(rows) >= max_files or total >= max_chars:
                rows.append("…（清单已截断，用 list 查看目录）")
                return "\n".join(rows)
    return "\n".join(rows)


def read_file(
    base: Path | str | None = None,
    rel: Any = "",
    *,
    offset: int = 1,
    limit: int = 200,
    max_chars: int = MAX_READ_CHARS,
) -> dict[str, Any]:
    clean, path = _existing_file(base, rel)
    raw = path.read_bytes()[:MAX_READ_BYTES]
    if b"\x00" in raw[:4096]:
        raise FsError(f"二进制文件不支持读取文本: {clean}")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("utf-8", "replace")
    lines = text.splitlines()
    try:
        start = max(1, int(offset or 1))
        cnt = max(1, min(int(limit or 200), 2000))
    except (TypeError, ValueError):
        raise FsError("offset 与 limit 须为整数")
    picked = lines[start - 1 : start - 1 + cnt]
    out = "\n".join(picked)
    truncated = start - 1 + cnt < len(lines) or len(raw) >= MAX_READ_BYTES
    if len(out) > max_chars:
        out = out[:max_chars]
        truncated = True
    return {
        "path": clean,
        "text": out,
        "offset": start,
        "lines": len(picked),
        "total_lines": len(lines),
        "truncated": truncated,
    }


def grep(
    base: Path | str | None = None,
    pattern: str = "",
    *,
    rel: Any = "",
    glob: str = "",
    max_hits: int = MAX_GREP_HITS,
) -> dict[str, Any]:
    b = _base(base)
    try:
        rx = re.compile(str(pattern or ""))
    except re.error as e:
        raise FsError(f"正则非法: {e}")
    if not str(pattern or ""):
        raise FsError("pattern 为空")
    clean, root_path = resolve(base, rel, allow_empty=True)
    if not root_path.exists():
        raise FsError(f"路径不存在: {clean or '.'}")
    files: list[Path] = []
    if root_path.is_file():
        files = [root_path]
    else:
        for dirpath, dirnames, filenames in os.walk(root_path):
            rel_dir = Path(dirpath).relative_to(b)
            dirnames[:] = sorted(
                d for d in dirnames if d not in SKIP_DIRS and d != ".git" and not (rel_dir == Path(".") and _denied(d))
            )
            for fn in sorted(filenames):
                if glob and not fnmatch.fnmatch(fn, glob):
                    continue
                p = Path(dirpath) / fn
                if p.suffix.lower() in BINARY_EXTS:
                    continue
                files.append(p)
                if len(files) >= MAX_GREP_FILES:
                    break
            if len(files) >= MAX_GREP_FILES:
                break
    matches: list[dict[str, Any]] = []
    truncated = False
    for f in files:
        try:
            raw = f.read_bytes()[:400_000]
        except OSError:
            continue
        if b"\x00" in raw[:2048]:
            continue
        text = raw.decode("utf-8", "replace")
        for i, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                relp = str(f.relative_to(b)).replace(os.sep, "/")
                matches.append({"path": relp, "line": i, "text": line.strip()[:200]})
                if len(matches) >= int(max_hits):
                    truncated = True
                    break
        if truncated:
            break
    return {"matches": matches, "count": len(matches), "truncated": truncated or len(files) >= MAX_GREP_FILES}


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".omni-tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.replace(tmp, path)


def write_file(base: Path | str | None = None, rel: Any = "", content: Any = "") -> dict[str, Any]:
    clean, path = resolve(base, rel)
    if not isinstance(content, str):
        raise FsError("content 须为字符串")
    if len(content) > MAX_WRITE_CHARS:
        raise FsError(f"内容超过上限 {MAX_WRITE_CHARS} 字")
    if path.exists() and path.is_dir():
        raise FsError(f"目标是目录: {clean}")
    existed = path.exists()
    if not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        if not _inside(_base(base), path.parent.resolve(strict=False)):
            raise FsError("路径超出项目根")
    _write_text(path, content)
    return {"path": clean, "created": not existed, "chars": len(content), "lines": content.count("\n") + 1}


def patch_file(base: Path | str | None = None, rel: Any = "", edits: Any = None) -> dict[str, Any]:
    clean, path = _existing_file(base, rel)
    if not isinstance(edits, list) or not edits:
        raise FsError("edits 须为非空列表")
    text = path.read_text(encoding="utf-8")
    for i, ed in enumerate(edits):
        if not isinstance(ed, dict):
            raise FsError(f"edits[{i}] 须为对象")
        old = ed.get("old")
        new = ed.get("new")
        if not isinstance(old, str) or not isinstance(new, str) or not old:
            raise FsError(f"edits[{i}] 缺少 old 或 new")
        if old == new:
            raise FsError(f"edits[{i}] 新旧内容相同")
        n = text.count(old)
        if n != 1:
            raise FsError(f"edits[{i}].old 出现 {n} 次（须恰好 1 次）")
        text = text.replace(old, new, 1)
    if len(text) > MAX_WRITE_CHARS:
        raise FsError(f"替换后内容超过上限 {MAX_WRITE_CHARS} 字")
    _write_text(path, text)
    return {"path": clean, "applied": len(edits), "chars": len(text)}


def mkdir(base: Path | str | None = None, rel: Any = "") -> dict[str, Any]:
    clean, path = resolve(base, rel)
    if path.exists():
        if path.is_dir():
            return {"path": clean, "existed": True}
        raise FsError(f"同名文件已存在: {clean}")
    path.mkdir(parents=True, exist_ok=True)
    return {"path": clean, "existed": False}


def delete_path(base: Path | str | None = None, rel: Any = "") -> dict[str, Any]:
    clean, path = resolve(base, rel)
    if path == _base(base):
        raise FsError("不得删除项目根")
    if not path.exists() and not path.is_symlink():
        raise FsError(f"路径不存在: {clean}")
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
        kind = "dir"
    else:
        path.unlink()
        kind = "file"
    return {"path": clean, "type": kind, "deleted": True}


def _split_argv(argv: Any) -> list[str]:
    if isinstance(argv, (list, tuple)):
        out = [str(x) for x in argv if str(x) != ""]
    elif isinstance(argv, str):
        out = shlex.split(argv, posix=False)
        out = [x[1:-1] if len(x) >= 2 and x[0] == x[-1] and x[0] in "\"'" else x for x in out]
    else:
        raise FsError("argv 须为字符串列表或命令字符串")
    if not out:
        raise FsError("命令为空")
    return out


def run_command(
    base: Path | str | None = None,
    argv: Any = None,
    *,
    cwd: Any = "",
    timeout: float = 60.0,
) -> dict[str, Any]:
    """在项目根内执行命令，返回退出码与截断后的输出；非零退出不抛异常。"""
    parts = _split_argv(argv)
    _, cwd_path = resolve(base, cwd, allow_empty=True)
    if not cwd_path.is_dir():
        raise FsError(f"cwd 不存在: {cwd or '.'}")
    try:
        tmo = max(1.0, min(float(timeout or 60), MAX_TIMEOUT))
    except (TypeError, ValueError):
        raise FsError("timeout 须为数字")
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    t0 = time.perf_counter()
    try:
        cp = subprocess.run(
            parts, cwd=str(cwd_path), env=env, capture_output=True, timeout=tmo, shell=False
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "exit_code": None,
            "stdout": "",
            "stderr": f"命令超时（{tmo:g} 秒）",
            "duration_ms": int((time.perf_counter() - t0) * 1000),
        }
    except OSError as e:
        raise FsError(f"命令启动失败: {e}")
    stdout = (cp.stdout or b"").decode("utf-8", "replace").strip()
    stderr = (cp.stderr or b"").decode("utf-8", "replace").strip()
    return {
        "ok": cp.returncode == 0,
        "exit_code": cp.returncode,
        "stdout": stdout[:MAX_OUTPUT] + ("…（截断）" if len(stdout) > MAX_OUTPUT else ""),
        "stderr": stderr[:2000] + ("…（截断）" if len(stderr) > 2000 else ""),
        "duration_ms": int((time.perf_counter() - t0) * 1000),
    }
