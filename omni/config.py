"""配置与路径。零第三方依赖。"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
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
    media = _normalize_media(raw.get("media"), providers)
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
            | {
                str(m.get("model"))
                for m in media
                if m.get("provider") == name and m.get("model")
            }
        )
        out.append({"name": name, "base_url": str(p.get("base_url") or ""), "models": models})
    return out


def _normalize_media(raw: Any, providers: dict[str, Any]) -> list[dict]:
    """把 models.json 的 media 节（按模态分组的对象或带 modality 的数组）规范成列表。"""
    rows: list[tuple[str, dict]] = []
    if isinstance(raw, dict):
        for mod, items in raw.items():
            if isinstance(items, dict):
                items = [items]
            if not isinstance(items, list):
                continue
            for it in items:
                if isinstance(it, dict):
                    rows.append((str(mod), it))
                elif isinstance(it, str) and it.strip():
                    rows.append((str(mod), {"name": it.strip()}))
    elif isinstance(raw, list):
        for it in raw:
            if isinstance(it, dict):
                rows.append((str(it.get("modality") or ""), it))
    out: list[dict] = []
    for mod, it in rows:
        modality = str(it.get("modality") or mod or "").strip().lower()
        name = str(it.get("name") or it.get("model") or "").strip()
        if not (modality and name):
            continue
        provider = str(it.get("provider") or "").strip()
        if provider and provider not in providers:
            continue
        cost_raw = it.get("cost")
        cost: float | None
        try:
            cost = (
                float(cost_raw)
                if cost_raw is not None and not isinstance(cost_raw, bool)
                else None
            )
        except (TypeError, ValueError):
            cost = None
        out.append(
            {
                "name": name,
                "modality": modality,
                "provider": provider,
                "model": str(it.get("model") or name).strip(),
                "description": str(it.get("description") or "").strip(),
                "capability": str(it.get("capability") or "").strip(),
                "cost": cost,
            }
        )
    return out


@dataclass(frozen=True)
class ModelSpec:
    tier: str
    provider: str
    model: str
    label: str = ""
    description: str = ""
    tags: tuple[str, ...] = ()
    cost: float | None = None

    @property
    def ref(self) -> str:
        return f"{self.provider}/{self.model}"

    def to_dict(self) -> dict:
        return {
            "tier": self.tier,
            "provider": self.provider,
            "model": self.model,
            "ref": self.ref,
            "label": self.label,
            "description": self.description,
            "tags": list(self.tags),
            "cost": self.cost,
        }


@dataclass
class Registry:
    tiers: dict[str, ModelSpec]
    providers: dict[str, dict[str, Any]]
    # 当前请求的登录用户；非空时模型调用优先使用该用户自己的 API Key
    user_id: int | None = None
    # 媒体模型名录（models.json 的 media 节）：图片/视频/语音等非 LLM 模型
    media: list[dict] = field(default_factory=list)

    def spec(self, tier: str) -> ModelSpec:
        if tier not in self.tiers:
            raise ConfigError(f"未注册的档位: {tier}")
        return self.tiers[tier]

    def ref(self, tier: str) -> str:
        return self.spec(tier).ref


def provider_key_available(registry: Registry, provider: str, user_id: int | None = None) -> bool:
    """当前身份能否解析到该 provider 的 API Key（用户 Key 优先，其次 CLI 回退）。"""
    if not provider:
        return False
    prov = (registry.providers or {}).get(provider)
    if not isinstance(prov, dict):
        return False
    uid = registry.user_id if user_id is None else user_id
    try:
        return bool(resolve_api_key(prov, provider=provider, user_id=uid))
    except Exception:
        return False


def tier_catalog(registry: Registry, user_id: int | None = None) -> list[dict]:
    """LLM 档位名录（含元数据与 Key 可用性），供编排器按任务选型。"""
    uid = registry.user_id if user_id is None else user_id
    out: list[dict] = []
    for spec in (registry.tiers or {}).values():
        row = spec.to_dict()
        row["available"] = provider_key_available(registry, spec.provider, uid)
        out.append(row)
    return out


def media_catalog(registry: Registry, user_id: int | None = None) -> list[dict]:
    """媒体模型名录（含 Key 可用性），供 oct 为画布节点/组件调用选模型。"""
    uid = registry.user_id if user_id is None else user_id
    out: list[dict] = []
    for m in getattr(registry, "media", None) or []:
        row = dict(m)
        row["available"] = provider_key_available(registry, str(m.get("provider") or ""), uid)
        out.append(row)
    return out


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
        label = str(t.get("label") or "").strip()
        description = str(t.get("description") or "").strip()
        raw_tags = t.get("tags") or []
        if isinstance(raw_tags, str):
            raw_tags = [raw_tags]
        tags = (
            tuple(str(x).strip() for x in raw_tags if str(x).strip())
            if isinstance(raw_tags, list)
            else ()
        )
        cost_raw = t.get("cost")
        try:
            cost = (
                float(cost_raw)
                if cost_raw is not None and not isinstance(cost_raw, bool)
                else None
            )
        except (TypeError, ValueError):
            cost = None
        tiers[tier] = ModelSpec(
            tier=tier,
            provider=pname,
            model=model,
            label=label,
            description=description,
            tags=tags,
            cost=cost,
        )
    return Registry(
        tiers=tiers,
        providers=providers,
        user_id=user_id,
        media=_normalize_media(raw.get("media"), providers),
    )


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
