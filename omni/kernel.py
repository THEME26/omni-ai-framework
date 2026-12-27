"""小内核：用量记账、oct 动作解析、策略格式校验。

不决定做什么，不判停，不限制编排。
"""
from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, field

from omni.config import ConfigError, Registry


class PolicyError(ConfigError):
    pass


@dataclass
class Budget:
    limit_tokens: int
    warn_ratio: float = 0.8
    spent_tokens: int = 0
    calls: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def add(self, prompt_tokens: int, completion_tokens: int) -> None:
        with self._lock:
            self.spent_tokens += int(prompt_tokens) + int(completion_tokens)
            self.calls += 1

    @property
    def remaining(self) -> int:
        return max(0, self.limit_tokens - self.spent_tokens)

    def near_limit(self) -> bool:
        if self.limit_tokens <= 0:
            return False
        return self.spent_tokens >= self.limit_tokens * self.warn_ratio

    def view(self) -> dict:
        pct = (self.spent_tokens / self.limit_tokens * 100.0) if self.limit_tokens > 0 else 0.0
        return {
            "spent_tokens": self.spent_tokens,
            "limit_tokens": self.limit_tokens,
            "remaining_tokens": self.remaining,
            "percent": round(pct, 1),
            "calls": self.calls,
        }

    def to_dict(self) -> dict:
        return {
            "limit_tokens": self.limit_tokens,
            "warn_ratio": self.warn_ratio,
            "spent_tokens": self.spent_tokens,
            "calls": self.calls,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Budget":
        return cls(
            limit_tokens=int(d.get("limit_tokens", 0)),
            warn_ratio=float(d.get("warn_ratio", 0.8)),
            spent_tokens=int(d.get("spent_tokens", 0)),
            calls=int(d.get("calls", 0)),
        )


VALID_ACTIONS = (
    "answer", "propose_plan", "spawn_swarm", "evaluate", "ask_user", "deliver",
    "use_pattern", "evolve", "call", "graph",
)

EVOLVE_KINDS = ("skill", "mcp", "component", "pattern", "kernel", "template", "contract", "port_type")

GRAPH_TOOLS = (
    "list", "read", "create", "add_node", "update_params", "remove_node",
    "connect", "disconnect", "group_shots", "rebuild_shot", "run", "export", "diff",
)


@dataclass(frozen=True)
class Action:
    name: str
    args: dict


def _extract_json(text: str) -> dict | None:
    """从模型输出中提取第一个可解析的 JSON 对象，容忍前后缀与代码围栏。"""
    s = (text or "").strip()
    if not s:
        return None
    candidates: list[str] = []
    start = s.find("{")
    while start != -1:
        depth = 0
        in_str = False
        esc = False
        end = -1
        for i in range(start, len(s)):
            ch = s[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end = i
                        break
        if end != -1:
            candidates.append(s[start : end + 1])
        start = s.find("{", start + 1)
    # 贪心兜底：模型输出里带零散花括号时仍尝试最后一整段
    first, last = s.find("{"), s.rfind("}")
    if first != -1 and last > first:
        whole = s[first : last + 1]
        if whole not in candidates:
            candidates.append(whole)
    for c in candidates:
        try:
            obj = json.loads(c)
        except Exception:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def parse_action(text: str) -> Action | None:
    """解析 oct 输出的动作 JSON；格式不合法返回 None，由编排器重试与兜底。"""
    obj = _extract_json(text)
    if obj is None:
        return None
    name = str(obj.get("action") or obj.get("type") or "").strip().lower()
    if name not in VALID_ACTIONS:
        return None
    reason = str(obj.get("reason") or "").strip()[:1000]

    if name == "answer":
        body = str(obj.get("text") or obj.get("answer") or "").strip()
        if not body:
            return None
        return Action(name, {"text": body, "reason": reason})

    if name == "propose_plan":
        plan = str(obj.get("plan") or obj.get("text") or "").strip()
        if not plan:
            return None
        args = {"plan": plan, "reason": reason}
        ptier = str(obj.get("tier") or "").strip().lower()
        if ptier:
            args["tier"] = ptier
        return Action(name, args)

    if name == "spawn_swarm":
        raw = obj.get("tasks") or obj.get("roles") or []
        tasks: list[dict] = []
        if isinstance(raw, list):
            for t in raw:
                if not isinstance(t, dict):
                    continue
                tname = str(t.get("name") or "").strip()[:40]
                task = str(t.get("task") or t.get("focus") or t.get("instruction") or "").strip()[:800]
                tier = str(t.get("tier") or "").strip().lower()
                if tname and task:
                    item = {"name": tname, "task": task}
                    if tier:
                        item["tier"] = tier
                    raw_assets = t.get("assets") or []
                    if isinstance(raw_assets, str):
                        raw_assets = [raw_assets]
                    if isinstance(raw_assets, list):
                        refs: list[str] = []
                        for x in raw_assets:
                            s = str(x).strip()[:40]
                            if s and s not in refs:
                                refs.append(s)
                        if refs:
                            item["assets"] = refs
                    mt = t.get("max_tokens")
                    if isinstance(mt, str) and mt.strip().isdigit():
                        mt = int(mt.strip())
                    if isinstance(mt, int) and not isinstance(mt, bool) and mt > 0:
                        item["max_tokens"] = mt
                    tasks.append(item)
        if not tasks:
            return None
        return Action(name, {"tasks": tasks, "reason": reason})

    if name == "evaluate":
        raw = obj.get("assets") or obj.get("asset_ids") or obj.get("candidates") or []
        if isinstance(raw, str):
            raw = [raw]
        assets: list[str] = []
        if isinstance(raw, list):
            for x in raw:
                s = str(x).strip()[:40]
                if s and s not in assets:
                    assets.append(s)
        if not assets:
            return None
        raw_ev = obj.get("evaluators", obj.get("dims"))
        override = None
        if isinstance(raw_ev, str) and raw_ev.strip().isdigit():
            raw_ev = int(raw_ev.strip())
        if isinstance(raw_ev, int) and not isinstance(raw_ev, bool) and raw_ev >= 1:
            override = min(int(raw_ev), 64)
        elif isinstance(raw_ev, list):
            names = []
            for x in raw_ev:
                s = str(x).strip()[:40]
                if s and s not in names:
                    names.append(s)
            if names:
                override = names[:16]
        return Action(name, {"assets": assets, "evaluators": override, "reason": reason})

    if name == "ask_user":
        q = str(obj.get("question") or obj.get("text") or "").strip()
        if not q:
            return None
        raw_opts = obj.get("options") or obj.get("choices") or []
        if isinstance(raw_opts, (str, dict)):
            raw_opts = [raw_opts]
        options: list[str] = []
        if isinstance(raw_opts, list):
            for o in raw_opts:
                label = o.get("label") if isinstance(o, dict) else o
                s = str(label or "").strip()[:80]
                if s and s not in options:
                    options.append(s)
        options = options[:4]
        raw_rec = obj.get("recommended")
        if raw_rec is None:
            raw_rec = obj.get("default")
        recommended = ""
        if isinstance(raw_rec, bool):
            recommended = ""
        elif isinstance(raw_rec, int):
            if 0 <= raw_rec < len(options):
                recommended = options[raw_rec]
        else:
            s = str(raw_rec or "").strip()[:80]
            if s in options:
                recommended = s
        return Action(
            name,
            {"question": q[:600], "options": options, "recommended": recommended, "reason": reason},
        )

    if name == "use_pattern":
        ref = str(obj.get("pattern") or obj.get("name") or obj.get("id") or "").strip()[:60]
        if not ref:
            return None
        return Action(name, {"pattern": ref, "reason": reason})

    if name == "evolve":
        ek = str(obj.get("kind") or "").strip().lower()[:20]
        req = str(obj.get("instruction") or obj.get("request") or obj.get("text") or "").strip()[:2000]
        aid = str(obj.get("asset_id") or "").strip()[:40]
        if not aid and isinstance(obj.get("assets"), list) and obj["assets"]:
            aid = str(obj["assets"][0]).strip()[:40]
        if ek not in EVOLVE_KINDS or (not req and not aid):
            return None
        nm = str(obj.get("name") or "").strip()[:60]
        args = {"kind": ek, "request": req, "name": nm, "reason": reason}
        if aid:
            args["asset_id"] = aid
        return Action(name, args)

    if name == "graph":
        tool = str(obj.get("tool") or obj.get("op") or "").strip().lower()
        if tool not in GRAPH_TOOLS:
            return None
        gargs = {k: v for k, v in obj.items() if k not in ("action", "type", "tool", "op", "reason")}
        args = {"tool": tool, "args": gargs, "reason": reason}
        return Action(name, args)

    if name == "call":
        cname = str(obj.get("name") or obj.get("component") or obj.get("capability") or "").strip()[:60]
        raw_args = obj.get("args")
        if raw_args is None:
            raw_args = obj.get("arguments") or {}
        if not cname or not isinstance(raw_args, dict):
            return None
        return Action(name, {"name": cname, "args": raw_args, "reason": reason})

    # deliver：asset_id 与 text 可为空，空则交付当前最佳素材
    asset_id = str(obj.get("asset_id") or "").strip()[:40]
    body = str(obj.get("text") or "").strip()
    return Action("deliver", {"asset_id": asset_id, "text": body, "reason": reason})


def validate_policy(policy: dict, registry: Registry, roles: dict | None = None) -> None:
    """只做格式校验：字段存在、数值合法、引用已注册。"""
    errs: list[str] = []
    if not isinstance(policy, dict):
        raise PolicyError("策略根节点须为对象")

    dials = policy.get("dials")
    evaluators = policy.get("evaluators")
    budget = policy.get("budget")
    if not isinstance(dials, dict) or not dials:
        errs.append("dials 为空")
        dials = {}
    if not isinstance(evaluators, list) or not evaluators:
        errs.append("evaluators 为空")
        evaluators = []
    if not isinstance(budget, dict):
        errs.append("budget 缺失")
        budget = {}

    for name, d in dials.items():
        if not isinstance(d, dict):
            errs.append(f"{name} 须为对象")
            continue
        v = d.get("evaluators")
        if not isinstance(v, int) or isinstance(v, bool) or v < 1:
            errs.append(f"{name}.evaluators 须为 >= 1 的整数")
        elif evaluators and v > len(evaluators):
            errs.append(f"{name}.evaluators={v} 超过评估器池 {len(evaluators)}")

    for i, e in enumerate(evaluators):
        if not isinstance(e, dict):
            errs.append(f"evaluators[{i}] 须为对象")
            continue
        if e.get("tier") not in registry.tiers:
            errs.append(f"evaluators[{i}].tier 未注册")
        if not e.get("dimension"):
            errs.append(f"evaluators[{i}].dimension 为空")
        w = e.get("weight")
        if not isinstance(w, (int, float)) or isinstance(w, bool) or w <= 0:
            errs.append(f"evaluators[{i}].weight 须为正数")

    dt = budget.get("default_tokens")
    if not isinstance(dt, int) or isinstance(dt, bool) or dt <= 0:
        errs.append("budget.default_tokens 须为正整数")
    wr = budget.get("warn_ratio")
    if not isinstance(wr, (int, float)) or isinstance(wr, bool) or not (0 < wr <= 1):
        errs.append("budget.warn_ratio 须在 (0, 1]")

    pass_line = policy.get("pass", 7.0)
    if not isinstance(pass_line, (int, float)) or isinstance(pass_line, bool) or not (0 <= pass_line <= 10):
        errs.append("pass 须在 [0, 10]")

    oct_cfg = policy.get("oct")
    if oct_cfg is not None and not isinstance(oct_cfg, dict):
        errs.append("oct 须为对象")

    if roles is not None:
        for key in ("oct", "subagent", "compressor"):
            r = roles.get(key)
            if not isinstance(r, dict):
                errs.append(f"角色缺失: {key}")
                continue
            if r.get("tier") not in registry.tiers:
                errs.append(f"角色 {key} 指向未注册档位")
            if not str(r.get("system") or "").strip():
                errs.append(f"角色 {key} 缺少 system")
            if "max_tokens" in r:
                errs.append(f"角色 {key} 不应设置 max_tokens：输出上限由 oct 在 spawn_swarm 逐任务决定，缺省不限")
            et = r.get("enable_thinking")
            if et is not None and not isinstance(et, bool):
                errs.append(f"角色 {key}.enable_thinking 须为布尔")

    if errs:
        raise PolicyError("策略校验失败: " + "；".join(errs))


def fingerprint(requirement: str) -> str:
    return hashlib.sha1((requirement or "").strip().encode("utf-8")).hexdigest()[:12]
