"""模型调用：OpenAI 兼容端点（DashScope、Ollama），仅用标准库。"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from omni.config import Registry, resolve_api_key


class ProviderError(RuntimeError):
    pass


@dataclass
class ChatResult:
    text: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0
    finish_reason: str = ""


def _send_enable_thinking(provider: str, prov: dict) -> bool:
    """是否向该 provider 发送 enable_thinking：DashScope 默认发送，其它端点需显式开启。"""
    flag = prov.get("send_enable_thinking") if isinstance(prov, dict) else None
    if flag is not None:
        return bool(flag)
    if provider == "dashscope":
        return True
    return "dashscope" in str((prov or {}).get("base_url") or "").lower()


def _post(url: str, payload: dict, headers: dict, timeout: float) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def chat(
    registry: Registry,
    tier: str,
    messages: list[dict],
    *,
    temperature: float = 0.7,
    max_tokens: int | None = None,
    enable_thinking: bool | None = None,
    timeout: float = 240.0,
    retries: int = 1,
) -> ChatResult:
    spec = registry.spec(tier)
    prov = registry.providers[spec.provider]
    url = prov["base_url"].rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    key = resolve_api_key(prov, provider=spec.provider, user_id=getattr(registry, "user_id", None))
    if not key:
        raise ProviderError(
            f"未配置 API Key：请登录后到「配置」页为 {spec.provider} 添加 API Key，再重新发起任务"
        )
    headers["Authorization"] = f"Bearer {key}"
    payload: dict = {"model": spec.model, "messages": messages, "temperature": temperature}
    if max_tokens:
        payload["max_tokens"] = max_tokens
    if enable_thinking is not None and _send_enable_thinking(spec.provider, prov):
        payload["enable_thinking"] = bool(enable_thinking)

    last: Exception | None = None
    for attempt in range(retries + 1):
        t0 = time.perf_counter()
        try:
            data = _post(url, payload, headers, timeout)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            last = ProviderError(f"{spec.ref} HTTP {e.code}: {body}")
            if e.code in (429, 500, 502, 503) and attempt < retries:
                time.sleep(2.0 + attempt * 2)
                continue
            raise last
        except Exception as e:  # 超时、连接失败
            last = ProviderError(f"{spec.ref} 请求失败: {e}")
            if attempt < retries:
                time.sleep(1.5)
                continue
            raise last
        ms = int((time.perf_counter() - t0) * 1000)
        try:
            choice = data["choices"][0]
            text = choice["message"].get("content") or ""
            finish_reason = str(choice.get("finish_reason") or "")
        except Exception:
            raise ProviderError(f"{spec.ref} 响应缺少 choices: {str(data)[:200]}")
        usage = data.get("usage") or {}
        return ChatResult(
            text=text.strip(),
            model=spec.ref,
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            latency_ms=ms,
            finish_reason=finish_reason,
        )
    raise last if last else ProviderError(f"{spec.ref} 调用失败")
