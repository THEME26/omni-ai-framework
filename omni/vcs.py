"""git 基线、worktree fork 与合并/撤回：自我进化的隔离通道。

fork 为独立 worktree 目录（data/evo/<evoid>）加分支 omni/evo/<evoid>；
合并用 --no-ff 生成合并提交，回滚用 git revert -m 1 生成撤回提交。
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from omni import config as cfg

GITIGNORE_LINES = ("data/", ".workbuddy/", "apikey.txt", "__pycache__/", "*.pyc")
_TIMEOUT = 120


class VcsError(RuntimeError):
    """git 操作失败（未初始化、有冲突、主工作区不干净等）。"""


def _run(root: Path | str, args: list[str], *, check: bool = True) -> tuple[int, str, str]:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        cp = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            timeout=_TIMEOUT,
            env=env,
            shell=False,
        )
    except FileNotFoundError:
        raise VcsError("未找到 git 可执行文件")
    except subprocess.TimeoutExpired:
        raise VcsError(f"git {' '.join(args[:2])} 超时")
    out = (cp.stdout or b"").decode("utf-8", "replace").strip()
    err = (cp.stderr or b"").decode("utf-8", "replace").strip()
    if check and cp.returncode != 0:
        raise VcsError(f"git {' '.join(args[:2])} 失败: {(err or out)[:300]}")
    return cp.returncode, out, err


def is_repo(root: Path | str) -> bool:
    return (Path(root) / ".git").exists()


def head(root: Path | str) -> str:
    rc, out, _ = _run(root, ["rev-parse", "--verify", "HEAD"], check=False)
    return out if rc == 0 else ""


def _config_repo(root: Path | str) -> None:
    _run(root, ["config", "user.name", "omni"], check=False)
    _run(root, ["config", "user.email", "omni@local"], check=False)
    _run(root, ["config", "core.autocrlf", "false"], check=False)
    _run(root, ["config", "core.quotepath", "false"], check=False)


def ensure_repo(root: Path | str | None = None, message: str = "omni baseline") -> dict[str, Any]:
    """无仓库则初始化并提交基线；仓库存在但无提交时补建基线提交。"""
    r = Path(root if root is not None else cfg.ROOT).resolve()
    created = False
    if not is_repo(r):
        gi = r / ".gitignore"
        if not gi.exists():
            gi.write_text("\n".join(GITIGNORE_LINES) + "\n", encoding="utf-8")
        _run(r, ["init", "-b", "main"])
        created = True
    _config_repo(r)
    if not head(r):
        _run(r, ["add", "-A"])
        _run(r, ["commit", "-m", message])
    return {"root": str(r), "created": created, "head": head(r)}


def worktree_add(root: Path | str | None, evo_id: str) -> dict[str, Any]:
    """为候选创建 fork：分支 omni/evo/<id> 与 worktree 目录 data/evo/<id>。"""
    r = Path(root if root is not None else cfg.ROOT).resolve()
    if not is_repo(r) or not head(r):
        raise VcsError("仓库未初始化，先执行 ensure_repo")
    branch = f"omni/evo/{evo_id}"
    fork_dir = (cfg.DATA_DIR / "evo" / evo_id).resolve()
    fork_dir.parent.mkdir(parents=True, exist_ok=True)
    if fork_dir.exists():
        shutil.rmtree(fork_dir, ignore_errors=True)
    _run(r, ["worktree", "prune"], check=False)
    _run(r, ["branch", "-D", branch], check=False)
    base = head(r)
    _run(r, ["worktree", "add", "-b", branch, str(fork_dir), base])
    return {"branch": branch, "dir": str(fork_dir), "base": base}


def status_entries(root: Path | str) -> list[dict[str, str]]:
    """未提交改动列表（含未跟踪文件展开）；返回 [{code, path}]。"""
    rc, out, _ = _run(root, ["status", "--porcelain", "-uall"], check=False)
    entries: list[dict[str, str]] = []
    for line in out.splitlines():
        if len(line) < 4:
            continue
        code = line[:2].strip() or "?"
        path = line[3:].strip()
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        path = path.strip('"')
        entries.append({"code": "A" if code == "??" else code[:1], "path": path.replace("\\", "/")})
    return entries


def stage(root: Path | str) -> None:
    _run(root, ["add", "-A"])


def staged_changes(root: Path | str) -> list[dict[str, str]]:
    """已暂存改动（相对 HEAD）：[{code, path}]。"""
    _run(root, ["add", "-A"])
    rc, out, _ = _run(root, ["diff", "--cached", "--name-status"], check=False)
    changes: list[dict[str, str]] = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        code = parts[0][:1]
        path = parts[-1].strip().strip('"')
        changes.append({"code": code, "path": path.replace("\\", "/")})
    return changes


def diff_stat(root: Path | str) -> str:
    rc, out, _ = _run(root, ["diff", "--cached", "--stat"], check=False)
    lines = out.splitlines()
    return "；".join(lines[-1:])[:300]


def commit_dir(fork_dir: Path | str, message: str) -> str:
    stage(fork_dir)
    rc, _, _ = _run(fork_dir, ["diff", "--cached", "--quiet"], check=False)
    if rc == 0:
        raise VcsError("fork 内没有可提交的改动")
    _run(fork_dir, ["commit", "-m", message])
    return head(fork_dir)


def merge(root: Path | str, branch: str, message: str) -> str:
    """把候选分支合并回主干；主工作区不干净或冲突时拒绝。"""
    r = Path(root).resolve()
    dirty = status_entries(r)
    if dirty:
        raise VcsError(f"主工作区有未提交改动（{dirty[0]['path']} 等 {len(dirty)} 项），先提交或清理再合并")
    rc, out, err = _run(r, ["merge", "--no-ff", branch, "-m", message], check=False)
    if rc != 0:
        _run(r, ["merge", "--abort"], check=False)
        raise VcsError(f"合并失败: {(err or out)[:200]}")
    return head(r)


def remove_worktree(root: Path | str, fork_dir: Path | str, branch: str) -> None:
    r = Path(root).resolve()
    if fork_dir:
        _run(r, ["worktree", "remove", "--force", str(fork_dir)], check=False)
        shutil.rmtree(str(fork_dir), ignore_errors=True)
    if branch:
        _run(r, ["branch", "-D", branch], check=False)
    _run(r, ["worktree", "prune"], check=False)


def revert(root: Path | str | None, merge_sha: str) -> str:
    """撤回一次 --no-ff 合并，返回撤回提交 sha。"""
    r = Path(root if root is not None else cfg.ROOT).resolve()
    rc, out, err = _run(r, ["revert", "-m", "1", "--no-edit", merge_sha], check=False)
    if rc != 0:
        _run(r, ["revert", "--abort"], check=False)
        raise VcsError(f"撤回失败（有后续改动冲突）: {(err or out)[:200]}")
    return head(r)
