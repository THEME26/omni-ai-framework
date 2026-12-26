"""项目内工作目录：用户上传文件、建目录、下载；所有路径限制在根目录内。"""
from __future__ import annotations

import mimetypes
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from omni import config as cfg

MAX_UPLOAD = 100 * 1024 * 1024
MAX_LIST = 5000
_TRASH = ".trash"
_BAD_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


class WorkspaceError(ValueError):
    """工作目录操作失败（路径非法、文件不存在、超限等）。"""


def root() -> Path:
    r = Path(cfg.WORKSPACE_DIR).expanduser().resolve()
    r.mkdir(parents=True, exist_ok=True)
    return r


def _inside(base: str, target: str) -> bool:
    return target == base or target.startswith(base.rstrip(os.sep) + os.sep)


def _clean_rel(rel: str, *, allow_empty: bool) -> str:
    raw = str(rel or "").replace("\\", "/").strip()
    if raw in ("", "."):
        if allow_empty:
            return ""
        raise WorkspaceError("路径为空")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise WorkspaceError("须为工作目录内的相对路径")
    parts: list[str] = []
    for p in raw.split("/"):
        if p in ("", "."):
            continue
        if p == "..":
            raise WorkspaceError("路径不得包含 ..")
        if p == _TRASH:
            raise WorkspaceError("该目录为保留目录")
        if _BAD_CHARS.search(p) or p.endswith((" ", ".")):
            raise WorkspaceError(f"名称非法: {p}")
        if p.split(".", 1)[0].upper() in _RESERVED:
            raise WorkspaceError(f"名称非法: {p}")
        parts.append(p)
    if not parts:
        if allow_empty:
            return ""
        raise WorkspaceError("路径为空")
    return "/".join(parts)


def _resolve(rel: str, *, allow_empty: bool = True) -> tuple[str, Path]:
    base = root()
    clean = _clean_rel(rel, allow_empty=allow_empty)
    target = base / clean if clean else base
    resolved = target.resolve(strict=False)
    if not _inside(str(base), str(resolved)):
        raise WorkspaceError("路径超出工作目录")
    return clean, target


def _clean_filename(name: str) -> str:
    base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    base = _BAD_CHARS.sub("_", base).strip(" .")
    if not base or base in (".", ".."):
        raise WorkspaceError("文件名非法")
    if base.split(".", 1)[0].upper() in _RESERVED:
        raise WorkspaceError("文件名非法")
    if len(base.encode("utf-8")) > 180:
        stem, dot, ext = base.rpartition(".")
        if not dot:
            stem, ext = base, ""
        ext = ("." + ext) if dot else ""
        while len(stem.encode("utf-8")) + len(ext.encode("utf-8")) > 180:
            stem = stem[:-1]
        base = stem + ext
    return base


def _unique_target(dirpath: Path, name: str) -> Path:
    target = dirpath / name
    if not target.exists():
        return target
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    ext = ("." + ext) if dot else ""
    i = 1
    while True:
        cand = dirpath / f"{stem} ({i}){ext}"
        if not cand.exists():
            return cand
        i += 1


def _place(dir_rel: str, filename: str) -> tuple[str, Path]:
    clean_dir, dirpath = _resolve(dir_rel, allow_empty=True)
    if dirpath.exists() and not dirpath.is_dir():
        raise WorkspaceError("目标不是目录")
    if not dirpath.exists():
        dirpath.mkdir(parents=True, exist_ok=True)
        resolved = dirpath.resolve(strict=False)
        if not _inside(str(root()), str(resolved)):
            raise WorkspaceError("路径超出工作目录")
    name = _clean_filename(filename)
    target = _unique_target(dirpath, name)
    rel = str(target.relative_to(root())).replace(os.sep, "/")
    return rel, target


def upload(dir_rel: str, filename: str, data: bytes) -> dict[str, Any]:
    """写入上传内容；同名文件自动加序号，不覆盖已有文件。"""
    if not isinstance(data, (bytes, bytearray)):
        raise WorkspaceError("上传内容须为字节")
    if len(data) > MAX_UPLOAD:
        raise WorkspaceError(f"文件超过上限 {MAX_UPLOAD // (1024 * 1024)} MB")
    rel, target = _place(dir_rel, filename)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".up-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return {"path": rel, "name": target.name, "size": len(data)}


def upload_path(dir_rel: str, filename: str, src: Path) -> dict[str, Any]:
    """把已落盘的临时文件移入工作目录；跨盘时退回复制。"""
    src = Path(src)
    size = src.stat().st_size
    if size > MAX_UPLOAD:
        raise WorkspaceError(f"文件超过上限 {MAX_UPLOAD // (1024 * 1024)} MB")
    rel, target = _place(dir_rel, filename)
    try:
        shutil.move(str(src), str(target))
    except OSError:
        fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".up-")
        os.close(fd)
        try:
            shutil.copyfile(src, tmp)
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        try:
            src.unlink()
        except OSError:
            pass
    return {"path": rel, "name": target.name, "size": size}


def list_dir(rel: str = "") -> dict[str, Any]:
    base = root()
    clean, path = _resolve(rel, allow_empty=True)
    if not path.exists():
        raise WorkspaceError("目录不存在")
    if not path.is_dir():
        raise WorkspaceError("不是目录")
    entries: list[dict[str, Any]] = []
    for child in path.iterdir():
        if child.name == _TRASH:
            continue
        try:
            st = child.stat()
        except OSError:
            continue
        is_dir = child.is_dir()
        entries.append(
            {
                "name": child.name,
                "path": str(child.relative_to(base)).replace(os.sep, "/"),
                "type": "dir" if is_dir else "file",
                "size": 0 if is_dir else st.st_size,
                "mtime": int(st.st_mtime),
            }
        )
    entries.sort(key=lambda e: (0 if e["type"] == "dir" else 1, e["name"].lower()))
    truncated = len(entries) > MAX_LIST
    parent = ""
    if clean:
        parent = clean.rsplit("/", 1)[0] if "/" in clean else ""
    return {
        "root": str(base),
        "path": clean,
        "parent": parent,
        "entries": entries[:MAX_LIST],
        "truncated": truncated,
    }


def mkdir(rel: str) -> dict[str, Any]:
    clean, path = _resolve(rel, allow_empty=False)
    if path.exists():
        if path.is_dir():
            raise WorkspaceError("目录已存在")
        raise WorkspaceError("同名文件已存在")
    path.mkdir(parents=True, exist_ok=True)
    return {"path": clean}


def delete(rel: str) -> dict[str, Any]:
    """移入 .trash 保留，不直接永久删除。"""
    base = root()
    clean, path = _resolve(rel, allow_empty=False)
    if not path.exists() and not path.is_symlink():
        raise WorkspaceError("文件不存在")
    trash = base / _TRASH
    trash.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = trash / f"{stamp}_{path.name}"
    i = 1
    while dest.exists():
        dest = trash / f"{stamp}-{i}_{path.name}"
        i += 1
    shutil.move(str(path), str(dest))
    return {"path": clean, "trashed": str(dest.relative_to(base)).replace(os.sep, "/")}


def file_for_download(rel: str) -> tuple[Path, str, str, int]:
    clean, path = _resolve(rel, allow_empty=False)
    if not path.exists():
        raise WorkspaceError("文件不存在")
    if not path.is_file():
        raise WorkspaceError("不是文件")
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return path, path.name, mime, path.stat().st_size


def safe_upload_name(raw: str) -> str:
    return _clean_filename(raw)
