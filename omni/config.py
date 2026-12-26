"""配置与路径。零第三方依赖。"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path(os.environ.get("OMNI_CONFIG_DIR", ROOT / "config"))
DATA_DIR = Path(os.environ.get("OMNI_DATA_DIR", ROOT / "data"))
DB_PATH = DATA_DIR / "omni.db"
BLOB_DIR = DATA_DIR / "blobs"
WORKSPACE_DIR = Path(os.environ.get("OMNI_WORKSPACE_DIR", DATA_DIR / "workspace"))


class ConfigError(ValueError):
    pass


def resolve_api_key(prov: dict[str, Any], *, provider: str = "", user_id: int | None = None) -> str:
    """解析 provider 密钥。

    优先使用登录用户自己的 API Key（Web/多用户场景）；没有则回退到
    api_key_file / api_key_env（CLI 或本地开发）。
    """
    if user_id is not None and provider:
        from omni import auth  # 延迟导入，避免循环依赖

        key = auth.resolve_user_key(int(user_id), provider)
        if key:
            return key
    f = prov.get("api_key_file") or ""
    if f:
        p = Path(f)
        if not p.is_absolute():
            p = ROOT / p
        try:
            for line in p.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if not s or s.lower().startswith("allowedmodelname"):
                    continue
                return s
        except OSError:
            pass
    env = prov.get("api_key_env") or ""
    return os.environ.get(env, "") if env else ""


def list_provider_info(path: Path | None = None) -> list[dict]:
    """列出模型中注册的 provider（不含任何密钥）：名称、base_url、可用模型。"""
    path = path or (CONFIG_DIR / "models.json")
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    providers = raw.get("providers") or {}
    tiers = raw.get("tiers") or {}
    out: list[dict] = []
    for name, p in providers.items():
        if not isinstance(p, dict):
            continue
        models = sorted(
            {
                str(t.get("model"))
                for t in tiers.values()
                if isinstance(t, dict) and t.get("provider") == name and t.get("model")
            }
        )
        out.append({"name": name, "base_url": str(p.get("base_url") or ""), "models": models})
    return out


@dataclass(frozen=True)
class ModelSpec:
    tier: str
    provider: str
    model: str

    @property
    def ref(self) -> str:
        return f"{self.provider}/{self.model}"


@dataclass
class Registry:
    tiers: dict[str, ModelSpec]
    providers: dict[str, dict[str, Any]]
    # 当前请求的登录用户；非空时模型调用优先使用该用户自己的 API Key
    user_id: int | None = None

    def spec(self, tier: str) -> ModelSpec:
        if tier not in self.tiers:
            raise ConfigError(f"未注册的档位: {tier}")
        return self.tiers[tier]

    def ref(self, tier: str) -> str:
        return self.spec(tier).ref


def load_registry(path: Path | None = None, *, user_id: int | None = None) -> Registry:
    """加载模型注册表。密钥按请求用户解析，此处不再要求服务器预置密钥。"""
    path = path or (CONFIG_DIR / "models.json")
    if not path.exists():
        raise ConfigError(f"缺少模型注册表: {path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    providers = raw.get("providers") or {}
    tiers_raw = raw.get("tiers") or {}
    if not tiers_raw:
        raise ConfigError("models.json 缺少 tiers")
    tiers: dict[str, ModelSpec] = {}
    for tier, t in tiers_raw.items():
        pname = t.get("provider")
        model = t.get("model")
        if pname not in providers:
            raise ConfigError(f"档位 {tier} 引用了未定义的 provider: {pname}")
        prov = providers[pname]
        if not prov.get("base_url"):
            raise ConfigError(f"provider {pname} 缺少 base_url")
        if not model:
            raise ConfigError(f"档位 {tier} 缺少 model")
        tiers[tier] = ModelSpec(tier=tier, provider=pname, model=model)
    return Registry(tiers=tiers, providers=providers, user_id=user_id)


def load_policy(path: Path | None = None) -> dict:
    path = path or (CONFIG_DIR / "policy.json")
    if not path.exists():
        raise ConfigError(f"缺少策略文件: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ConfigError(f"策略文件不是合法 JSON: {e}")


def load_roles(path: Path | None = None) -> dict:
    path = path or (CONFIG_DIR / "roles.json")
    if not path.exists():
        raise ConfigError(f"缺少角色文件: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ConfigError(f"角色文件不是合法 JSON: {e}")
    roles = raw.get("roles")
    if not isinstance(roles, dict):
        raise ConfigError("roles.json 缺少 roles")
    return roles
