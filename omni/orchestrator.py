"""编排器：oct 自主决策循环。

orchestrator（oct）与用户权限对等，每步自主选择动作：直接作答、提交计划对齐、
派子 agent（swarm）、调独立评估、请用户介入、交付。格式是硬约束；档位、预算、模式等用户输入均为倾向建议。
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable

from omni import capabilities, config as cfg
from omni import canvas, evaluator, graph_tools, invoke, kernel, providers, store
from omni.config import Registry

_RECENT_ARTIFACTS = 4
_RECENT_PREVIEW = 1500
_OLD_PREVIEW = 140
_SUBAGENT_CONTEXT_ARTIFACTS = 3
_SUBAGENT_CONTEXT_PREVIEW = 600
_COMPRESS_TRIGGER = 4000
_DIGEST_MAX_CHARS = 400
_DIGEST_SHOW = 900
_PLANNER_SYSTEM = (
    "你是规划者（planner），负责为任务产出提交给用户确认的思考与计划。"
    "输出简洁可执行的计划正文：目标、步骤、交付物、需要用户确认的点；"
    "不要输出 JSON，不要复述角色分工或过程说明。"
)


def _model_catalog_lines(roles: dict, registry: Registry, user_id: int | None) -> list[str]:
    """把可选 LLM 档位与媒体模型名录注入 oct 上下文（Key 是否可用标 ✅/⚠️）。"""
    lines: list[str] = []
    tiers = cfg.tier_catalog(registry, user_id=user_id)
    if tiers:
        role_tags: dict[str, list[str]] = {}
        for rk, tag in (("oct", "主脑"), ("subagent", "子 agent 默认"), ("compressor", "压缩")):
            t = str((roles.get(rk) or {}).get("tier") or "")
            if t:
                role_tags.setdefault(t, []).append(tag)
        lines.append(
            "可选模型档位（spawn_swarm 子任务用 tier 选档，propose_plan 用 tier 指定规划模型；"
            "按任务性质自行选择，优先用标 ✅ 可用的）："
        )
        for t in tiers:
            mark = "✅" if t["available"] else "⚠️未配置Key"
            parts = [f"- {t['tier']} {mark} | {t['provider']}/{t['model']}"]
            if t.get("label"):
                parts.append(str(t["label"]))
            if t.get("tags"):
                parts.append("擅长：" + "、".join(t["tags"]))
            if t.get("description"):
                parts.append(str(t["description"])[:80])
            if t.get("cost") is not None:
                parts.append(f"相对成本 {t['cost']:g}")
            if t["tier"] in role_tags:
                parts.append("/".join(role_tags[t["tier"]]) + "默认")
            lines.append(" | ".join(parts))
        lines.append("")
    media = cfg.media_catalog(registry, user_id=user_id)
    if media:
        default_caps = {"image": "dashscope_t2i", "video": "dashscope_i2v", "audio": "dashscope_tts"}
        lines.append(
            "可选媒体模型（图片/视频/语音等；画布节点改 params.model、call 组件传 args.model；"
            "按质量与价格自选，优先用标 ✅ 可用的）："
        )
        for m in media:
            mark = "✅" if m["available"] else "⚠️未配置Key"
            cap = m.get("capability") or default_caps.get(m["modality"], "")
            parts = [f"- [{m['modality']}] {m['name']} {mark}", f"model 参数填 {m['model']}"]
            if m.get("provider"):
                parts.append(f"provider {m['provider']}")
            if cap:
                parts.append(f"组件 {cap}")
            if m.get("cost") is not None:
                parts.append(f"参考价 {m['cost']:g}")
            if m.get("description"):
                parts.append(str(m["description"])[:80])
            lines.append(" | ".join(parts))
        lines.append("")
    return lines


def _planner_messages(st: dict, draft: str) -> list[dict]:
    lines = [f"需求：\n{st.get('requirement') or ''}\n"]
    replies = st.get("user_replies") or []
    if replies:
        lines.append("用户回复（视为新指示）：")
        for r in replies[-6:]:
            lines.append(f"- 第 {r.get('round')} 步后：{r.get('text')}")
        lines.append("")
    arts = st.get("artifacts") or []
    if arts:
        lines.append("已有素材：")
        for a in arts[-10:]:
            lines.append(f"- {a.get('id')} | {a.get('kind')} | {a.get('title') or ''}")
        lines.append("")
    lines.append(f"主脑（oct）拟定的计划草稿/要点（可修正、补全或重写）：\n{draft}")
    return [
        {"role": "system", "content": _PLANNER_SYSTEM},
        {"role": "user", "content": "\n".join(lines)},
    ]


@dataclass
class RunResult:
    task_id: str
    artifact_asset_id: str | None
    final_score: float | None
    rounds: int
    artifact_text: str
    dial: str
    status: str = "done"
    question: str = ""
    spent_tokens: int = 0
    budget_tokens: int = 0


class Sidecar:
    """旁路写入：不阻塞主流程，写入失败不影响成品。"""

    def __init__(self, async_mode: bool = True, max_workers: int = 1):
        self._pool = (
            ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="sidecar") if async_mode else None
        )
        self._futs = []

    def submit(self, fn: Callable, *args, **kwargs) -> None:
        if self._pool is None:
            try:
                fn(*args, **kwargs)
            except Exception as e:
                print(f"[sidecar] 写入失败: {e}", file=sys.stderr)
            return

        def _run():
            try:
                fn(*args, **kwargs)
            except Exception as e:
                print(f"[sidecar] 写入失败: {e}", file=sys.stderr)

        self._futs.append(self._pool.submit(_run))

    def flush(self) -> None:
        for f in self._futs:
            f.result()
        if self._pool is not None:
            self._pool.shutdown(wait=True)


def _msgs_sha(messages: list[dict]) -> str:
    return hashlib.sha1(json.dumps(messages, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:10]


def _deliverables(st: dict) -> list[dict]:
    """计划文本供对齐用，不计入可交付素材。"""
    return [a for a in (st.get("artifacts") or []) if a.get("kind") != "plan"]


def _best_score(st: dict) -> float | None:
    vals = [
        s.get("score")
        for s in (st.get("scores") or {}).values()
        if isinstance(s.get("score"), (int, float))
    ]
    return float(max(vals)) if vals else None


def _register_asset(
    task_id: str,
    st: dict,
    text: str,
    kind: str,
    title: str,
    step: int,
    meta_extra: dict | None = None,
) -> str:
    meta = {"kind": kind, "title": title, "round": step, "dial": st.get("dial", "")}
    meta.update(meta_extra or {})
    aid = store.put_asset(
        text,
        type="text",
        source="ai",
        state="已生成",
        task_id=task_id,
        parent_id=st.get("req_asset") or None,
        meta=meta,
        user_id=int(st.get("user_id") or 0),
    )
    arts = st.setdefault("artifacts", [])
    if not any(a["id"] == aid for a in arts):
        arts.append({"id": aid, "kind": kind, "title": title, "round": step})
    return aid


def _deliver(
    task_id: str,
    st: dict,
    budget: kernel.Budget,
    policy: dict,
    side: Sidecar,
    *,
    step: int,
    asset_id: str | None = None,
    text: str | None = None,
    reason: str = "",
) -> RunResult:
    """交付成品：素材升格为成品，按评分定状态位，任务结束。"""
    scores = st.get("scores") or {}
    pass_line = float(policy.get("pass", 7.0))
    arts = _deliverables(st)
    if text:
        asset_id = _register_asset(task_id, st, text, "deliver", "交付文本", step)
    if not asset_id:
        scored = [
            (float(scores[a["id"]]["score"]), i, a["id"])
            for i, a in enumerate(arts)
            if a["id"] in scores and isinstance(scores[a["id"]].get("score"), (int, float))
        ]
        if scored:
            asset_id = max(scored)[2]
        elif arts:
            asset_id = arts[-1]["id"]
    if not asset_id:
        raise RuntimeError("无可用素材可交付")
    sc = (scores.get(asset_id) or {}).get("score")
    score = float(sc) if isinstance(sc, (int, float)) else None
    final_state = "已校验" if score is not None and score >= pass_line else "已生成"
    artifact_id = store.promote_asset(
        asset_id,
        final_state,
        {"final": True, "score": score, "round": step, "task_id": task_id, "inputs": [st.get("req_asset")]},
    )
    side.submit(
        store.add_decision,
        task_id,
        step,
        "emit",
        artifact_id,
        reason or f"状态位 {final_state}",
        {"score": score, "source": asset_id},
    )
    side.flush()
    cp = json.loads(json.dumps(st, ensure_ascii=False))
    cp["budget"] = budget.to_dict()
    store.finish_task(
        task_id, status="done", rounds=step, best_score=score, artifact_asset=artifact_id, checkpoint=cp
    )
    return RunResult(
        task_id=task_id,
        artifact_asset_id=artifact_id,
        final_score=score,
        rounds=step,
        artifact_text=store.asset_text(artifact_id),
        dial=st.get("dial", "standard"),
        status="done",
        spent_tokens=budget.spent_tokens,
        budget_tokens=budget.limit_tokens,
    )


def _preview(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"…（共 {len(text)} 字）"


def _active_pattern(st: dict) -> dict | None:
    ref = st.get("pattern") or {}
    pid = ref.get("id") if isinstance(ref, dict) else ""
    if not pid:
        return None
    return store.get_pattern(pid)


def _oct_messages(
    roles: dict,
    st: dict,
    budget_view: dict,
    policy: dict,
    eligible_n: int,
    budget_warn: bool = False,
    registry: Registry | None = None,
) -> list[dict]:
    swarm_cfg = policy.get("swarm") or {}
    setting = st.get("dispatch") or "auto"
    hint = {
        "auto": "auto（由你判断是否派发与派发数量）",
        "single": "single（用户建议少派或不派子 agent，由你决定）",
        "swarm": "swarm（用户建议多派子 agent 并行，数量由你决定）",
    }.get(setting, "auto（由你判断是否派发与派发数量）")
    agents = st.get("agents")
    agents_hint = f"，用户建议约 {int(agents)} 个子 agent（建议，可增减）" if agents else ""

    lines: list[str] = [f"需求：\n{st['requirement']}\n"]
    replies = st.get("user_replies") or []
    if replies:
        lines.append("用户回复（视为新指示）：")
        for r in replies[-8:]:
            tag = (
                "（系统自动推进）"
                if r.get("auto")
                else "（任务完成后追加，沿用本任务上下文）"
                if r.get("continue")
                else ""
            )
            lines.append(f"- 第 {r['round']} 步后{tag}：{r['text']}")
        lines.append("")
    if st.get("plan"):
        lines.append(f"当前计划：\n{st['plan']}\n")

    pat = _active_pattern(st)
    if pat:
        lines.append(
            f"当前 pattern（行为模式：{pat['name']} v{pat['version']}，id {pat['id']}；仅为倾向建议，按其调整工作方式，"
            f"与需求或用户指示冲突时以后者为准）：\n{pat['body']}\n"
        )
    else:
        pats = store.list_patterns(50)
        if pats:
            lines.append("可用 pattern（行为模式，契合时以 use_pattern 选用，也可不用）：")
            for p in pats:
                sm = f"：{p['summary']}" if p.get("summary") else ""
                lines.append(f"- {p['id']} | {p['name']} v{p['version']}{sm}")
            lines.append("")

    cap_lines: list[str] = []
    for label, kind in (("技能", "skill"), ("MCP", "mcp")):
        items = capabilities.list_capabilities(kind=kind, status="active", limit=30)
        if items:
            names = "、".join(f"{c['name']}（{c['summary'][:30]}）" if c.get("summary") else c["name"] for c in items)
            cap_lines.append(f"- {label}：{names}")
    if cap_lines:
        lines.append("已注册能力（可在子任务中引用，发现缺口时可用 evolve 生成）：")
        lines.extend(cap_lines)
        lines.append("")

    comps = capabilities.list_capabilities(kind="component", status="active", limit=50)
    if comps:
        lines.append("可调用组件（用 call 动作调用，name 填组件名，args 填参数对象）：")
        for c in comps:
            sp = c.get("spec") or {}
            row = f"- {c['name']} | {sp.get('type', '')}"
            if c.get("summary"):
                row += f" | {c['summary'][:60]}"
            sig = []
            for inp in invoke.describe_inputs(c):
                tag = inp["name"] + ("[素材ID]" if inp.get("type") == "asset" else "") + ("*" if inp.get("required") else "")
                extras = []
                if inp.get("description"):
                    extras.append(str(inp["description"])[:40])
                if "default" in inp:
                    extras.append("默认 " + json.dumps(inp["default"], ensure_ascii=False)[:30])
                if inp.get("enum"):
                    extras.append("可选 " + "/".join(str(x) for x in inp["enum"][:8]))
                sig.append(tag + (f"（{'，'.join(extras)}）" if extras else ""))
            if sig:
                row += " | 参数：" + "、".join(sig)
            else:
                row += " | 参数：无"
            lines.append(row)
        lines.append("")
    else:
        lines.append("可调用组件：无（可用 evolve kind=component 生成后再调用）。")
        lines.append("")

    if registry is not None:
        lines.extend(_model_catalog_lines(roles, registry, st.get("user_id")))

    lines.append(
        f"倾向与进度（以下用户输入均为倾向建议，不构成硬约束）：档位 {st.get('dial') or 'standard'}，"
        f"仅建议 evaluate 约 {eligible_n} 个评审维度，可按需增减；派发 {hint}{agents_hint}，"
        f"单次 spawn_swarm 数量与是否派发由你决定，不设固定上限"
        f"（子任务可用 assets 字段引用已有素材全文）；已完成 {int(st.get('round', 0))} 步，预算参考见文末。"
    )

    lines.append("主记忆（此前与用户沟通的记录，仅供判断参考，不自动生效）：")
    mem = store.recent_memory(limit=8, user_id=st.get("user_id"))
    mutes = mem.get("mutes") or []
    if mutes:
        lines.append("用户明确要求不再询问的类别（遇到同类情形直接按你的判断执行，不要提问）：")
        for m in mutes:
            text = str(m.get("about") or m.get("question") or "").replace("\n", " ").strip()
            lines.append(f"- {text[:140]}")
    else:
        lines.append("用户明确要求不再询问的类别：无")
    cases = mem.get("cases") or []
    if cases:
        lines.append(
            "此前询问判例（问题｜当时选项｜用户选择；要沿用其中做法时，在 ask_user 的 options 里写明“沿用上次：…”，由用户确认）："
        )
        for c in cases:
            qtxt = str(c.get("question") or c.get("about") or "").replace("\n", " ")[:90]
            otxt = " / ".join(c.get("options") or [])[:120] or "（无选项）"
            ctxt = str(c.get("chosen") or "").replace("\n", " ")[:60]
            lines.append(f"- {qtxt}｜{otxt}｜用户选：{ctxt}")
    else:
        lines.append("此前询问判例：无")
    lines.append("")

    arts = st.get("artifacts") or []
    if arts:
        lines.append("已产出素材（引用时写完整 id）：")
        recent_start = max(0, len(arts) - _RECENT_ARTIFACTS)
        digests = st.get("digests") or {}
        for i, a in enumerate(arts):
            full = store.asset_text(a["id"])
            dg = digests.get(a["id"]) or ""
            if dg:
                shown = (
                    _preview(dg, _DIGEST_SHOW)
                    + f"（自动压缩摘要，原文 {len(full)} 字；需全文在子任务 assets 引用或交付素材 id）"
                )
            else:
                shown = _preview(full, _RECENT_PREVIEW if i >= recent_start else _OLD_PREVIEW)
            lines.append(
                f"- {a['id']} | {a['kind']} | {a.get('title') or ''} | 第 {a['round']} 步：\n{shown}"
            )
    else:
        lines.append("已产出素材：无")

    scores = st.get("scores") or {}
    if scores:
        parts = []
        for aid, s in scores.items():
            sc = s.get("score")
            parts.append(f"{aid}={sc:.2f}" if isinstance(sc, (int, float)) else f"{aid}=未出分")
        lines.append("已有评分：" + "；".join(parts))

    trail = st.get("trail") or []
    if trail:
        lines.append("最近动作：")
        lines.extend(trail[-24:])

    note = st.get("fail_note")
    if note:
        lines.append(f"上次输出解析失败：{note}")
        lines.append(
            "请重新只输出一个合法 JSON 动作；长正文交给子 agent 生成素材，再用 evolve 的 asset_id 引用，"
            "不要把长文写进 instruction。"
        )

    if not st.get("canvas_id"):
        blob = st.get("requirement") or ""
        blob += " " + " ".join(str(r.get("text") or "") for r in (st.get("user_replies") or [])[-2:])
        if any(k in blob for k in ("视频", "短片", "短剧", "分镜", "成片", "配音", "画布", "工作流", "海报", "音频")):
            lines.append(
                "提示：需求涉及图片/视频/音频等媒体生产或工作流：可先用 action=graph tool=list 查看已有画布，"
                "或用 tool=create 从模板建画布（模板参数见下方），编辑后用 tool=run 运行；运行付费节点前先经用户同意；"
                "成品素材可用 deliver 的 asset_id 交付。"
            )
    try:
        lines.extend(graph_tools.prompt_context(st))
    except Exception as e:  # 画布上下文失败不影响编排
        lines.append(f"画布上下文读取失败：{type(e).__name__}: {e}")

    lines.append(
        f"预算参考：已用 {budget_view['spent_tokens']} / 参考 {budget_view['limit_tokens']} tokens"
        f"（{budget_view['percent']}%，剩余参考 {budget_view['remaining_tokens']}，已调用 {budget_view['calls']} 次）；"
        "用户预算为倾向建议，不构成硬上限。"
    )
    if budget_warn:
        lines.append("已接近或超过参考预算：继续、收尾或 ask_user 询问用户由你决定。")
    lines.append("按约定只输出一个 JSON 动作。")
    return [
        {"role": "system", "content": roles["oct"]["system"]},
        {"role": "user", "content": "\n".join(lines)},
    ]


_REF_TEXT_LIMIT = 14000


def _subagent_messages(roles: dict, st: dict, task: dict) -> list[dict]:
    plan = f"\n\n当前计划：\n{st['plan']}" if st.get("plan") else ""
    arts = st.get("artifacts") or []
    by_id = {a["id"]: a for a in arts}
    ref_ids = [aid for aid in (task.get("assets") or []) if aid in by_id]
    ctx = ""
    if ref_ids:
        blocks = []
        used = 0
        digests = st.get("digests") or {}
        for aid in ref_ids:
            text = store.asset_text(aid)
            remain = _REF_TEXT_LIMIT - used
            if len(text) > remain:
                dg = digests.get(aid) or ""
                if dg:
                    shown = f"{dg}（自动压缩摘要，原文 {len(text)} 字）"
                    used += len(shown)
                elif remain > 0:
                    shown = f"{text[:remain]}…（截断，原长 {len(text)} 字）"
                    used = _REF_TEXT_LIMIT
                else:
                    blocks.append(f"- {aid}：略（引用素材总量超过 {_REF_TEXT_LIMIT} 字上限）")
                    continue
            else:
                shown = text
                used += len(text)
            a = by_id[aid]
            blocks.append(f"- {aid} | {a['kind']} | {a.get('title') or ''}：\n{shown}")
        ctx = "\n\n指定素材：\n" + "\n\n".join(blocks)
    elif arts:
        blocks = []
        for a in arts[-_SUBAGENT_CONTEXT_ARTIFACTS:]:
            blocks.append(
                f"- {a['id']} | {a['kind']} | {a.get('title') or ''}：\n"
                f"{_preview(store.asset_text(a['id']), _SUBAGENT_CONTEXT_PREVIEW)}"
            )
        ctx = "\n\n已有素材（节选）：\n" + "\n".join(blocks)
    user = (
        f"总需求：\n{st['requirement']}{plan}{ctx}\n\n"
        f"你的任务：{task['name']}\n{task['task']}"
    )
    return [
        {"role": "system", "content": roles["subagent"]["system"]},
        {"role": "user", "content": user},
    ]


def _evidence(aid: str, meta: dict, st: dict) -> str:
    kind = meta.get("kind") or "素材"
    title = meta.get("title") or ""
    base = f"执行记录（系统生成）：素材 {aid} 由 {kind} 于第 {meta.get('round', '?')} 步产出"
    if title:
        base += f"（{title}）"
    if kind == "subagent":
        base += "；由编排者派发的子 agent 独立调用产出"
    elif kind == "plan":
        base += "；为编排者提交的用户对齐计划文本"
    elif kind == "answer":
        base += "；由编排者直接作答产出"
    else:
        base += "；由编排者综合各来源产出"
    parts: list[str] = []
    replies = st.get("user_replies") or []
    if replies:
        parts.append("用户回复：" + " | ".join(r["text"][:80] for r in replies[-4:]))
    trail_lines = st.get("trail") or []
    if trail_lines:
        parts.append("动作：" + "；".join(line[:70] for line in trail_lines[-10:]))
    if parts:
        base += "。任务进展（系统记录）：" + "。".join(parts)
    return base + "。"


def _select_evaluators(policy: dict, default: list[dict], override) -> list[dict]:
    """档位给出的评估器集合只是默认值；oct 可用 evaluate.evaluators 指定维度数或维度名。"""
    pool = policy.get("evaluators") or []
    if isinstance(override, int) and not isinstance(override, bool) and override > 0:
        picked = pool[: min(override, len(pool))]
        if picked:
            return picked
    if isinstance(override, list) and override:
        picked = []
        for name in override:
            for e in pool:
                if e.get("dimension") == name and e not in picked:
                    picked.append(e)
                    break
        if picked:
            return picked
    return default


def _drive(
    task_id: str,
    st: dict,
    budget: kernel.Budget,
    registry: Registry,
    policy: dict,
    roles: dict,
    complete: Callable,
    side: Sidecar,
) -> RunResult:
    dial = st["dial"]
    d = policy["dials"][dial]
    eligible = policy["evaluators"][: int(d["evaluators"])]
    req = st["requirement"]
    pass_line = float(policy.get("pass", 7.0))
    ledger_lock = threading.Lock()

    def ledger(rnd: int, dtype: str, choice: str, reason: str = "", detail: dict | None = None) -> None:
        side.submit(store.add_decision, task_id, rnd, dtype, choice, reason, detail or {})

    def account(res: providers.ChatResult) -> None:
        budget.add(res.prompt_tokens, res.completion_tokens)
        with ledger_lock:
            store.add_usage(task_id, res.prompt_tokens + res.completion_tokens)

    def call(role: str, messages: list[dict], tier: str | None = None, **kw) -> providers.ChatResult:
        r = roles.get(role) or roles["subagent"]
        if "enable_thinking" not in kw and r.get("enable_thinking") is not None:
            kw["enable_thinking"] = bool(r["enable_thinking"])
        res = complete(
            registry,
            tier or r["tier"],
            messages,
            temperature=float(r.get("temperature", 0.6)),
            **kw,
        )
        account(res)
        return res

    def judge_complete(reg, tier, messages, **kw) -> providers.ChatResult:
        res = complete(reg, tier, messages, **kw)
        account(res)
        return res

    def trail(line: str) -> None:
        st.setdefault("trail", []).append(line[:400])

    def compress_text(text: str, step: int, label: str) -> str:
        cron = roles.get("compressor") or roles["subagent"]
        msgs = [
            {"role": "system", "content": cron["system"]},
            {"role": "user", "content": f"目标字数：不超过 {_DIGEST_MAX_CHARS} 字\n\n原文：\n{text}"},
        ]
        try:
            res = call("compressor", msgs)
        except Exception as e:
            trail(f"第 {step} 步：自动压缩 {label} 失败（{e}），保留原文")
            ledger(step, "compress", label, f"失败: {e}", {})
            return ""
        dg = (res.text or "").strip()
        if not dg:
            trail(f"第 {step} 步：自动压缩 {label} 输出为空，保留原文")
            ledger(step, "compress", label, "输出为空，保留原文", {"tokens": res.prompt_tokens + res.completion_tokens})
            return ""
        ledger(
            step,
            "compress",
            label,
            f"{len(text)} 字 → {len(dg)} 字",
            {"tokens": res.prompt_tokens + res.completion_tokens, "model": res.model, "chars": len(text)},
        )
        trail(f"第 {step} 步：自动压缩 {label}：{len(text)} 字 → {len(dg)} 字")
        return dg

    def pause(
        question: str,
        kind: str,
        step: int,
        reason: str = "",
        options: list[str] | None = None,
        recommended: str = "",
    ) -> RunResult:
        trail(f"第 {step} 步：暂停等用户（{kind}）")
        st["pause_kind"] = kind
        st["last_question"] = question
        st["ask_options"] = list(options or [])
        st["ask_recommended"] = recommended or ""
        cp = json.loads(json.dumps(st, ensure_ascii=False))
        cp["budget"] = budget.to_dict()
        view = budget.view()
        store.pause_task(
            task_id,
            checkpoint=cp,
            question=question,
            rounds=step,
            best_score=_best_score(st),
            pause_kind=kind,
            options=st["ask_options"],
            recommended=st["ask_recommended"],
        )
        ledger(
            step,
            "ask_user",
            kind,
            reason or question[:120],
            {"view": view, "kind": kind, "options": st["ask_options"], "recommended": st["ask_recommended"]},
        )
        side.flush()
        return RunResult(
            task_id=task_id,
            artifact_asset_id=None,
            final_score=_best_score(st),
            rounds=step,
            artifact_text=question if kind == "plan" else "",
            dial=dial,
            status="waiting",
            question=question,
            spent_tokens=budget.spent_tokens,
            budget_tokens=budget.limit_tokens,
        )

    while True:
        step = int(st.get("round", 0)) + 1
        st["round"] = step

        view = budget.view()
        warn = budget.near_limit() or budget.remaining <= 0
        msgs = _oct_messages(roles, st, view, policy, len(eligible), budget_warn=warn, registry=registry)
        res = call("oct", msgs)
        action = kernel.parse_action(res.text)
        if action is None:
            st["parse_fail"] = int(st.get("parse_fail", 0)) + 1
            raw_text = res.text or ""
            finish = getattr(res, "finish_reason", "") or ""
            ledger(
                step,
                "oct",
                "parse_fail",
                f"输出无法解析为动作（原始输出 {len(raw_text)} 字，结束原因 {finish or '未知'}）",
                {
                    "raw": raw_text[:20000],
                    "tokens": res.prompt_tokens + res.completion_tokens,
                    "prompt_tokens": res.prompt_tokens,
                    "completion_tokens": res.completion_tokens,
                    "finish_reason": finish,
                },
            )
            trail(f"第 {step} 步：输出无法解析为动作（第 {st['parse_fail']} 次）")
            tail = raw_text[-160:].replace("\n", " ")
            if finish == "length" or res.completion_tokens == 0:
                cause = f"输出被长度上限截断（finish_reason={finish or '未知'}，原始输出 {len(raw_text)} 字）"
            elif finish == "content_filter":
                cause = f"输出被内容过滤中断（原始输出 {len(raw_text)} 字）"
            else:
                cause = f"输出不是合法动作 JSON（finish_reason={finish or '未知'}，原始输出 {len(raw_text)} 字）"
            st["fail_note"] = cause + (f"，结尾：{tail}" if tail else "")
            if st["parse_fail"] >= 2:
                trail("连续两次解析失败，兜底交付")
                if _deliverables(st):
                    return _deliver(
                        task_id, st, budget, policy, side, step=step, reason="编排输出连续解析失败，交付已有素材"
                    )
                raise RuntimeError("编排输出连续无法解析且无可用素材")
            continue

        st["parse_fail"] = 0
        st.pop("fail_note", None)
        ledger(
            step,
            "oct",
            action.name,
            str(action.args.get("reason") or ""),
            {
                "tokens": res.prompt_tokens + res.completion_tokens,
                "prompt_tokens": res.prompt_tokens,
                "completion_tokens": res.completion_tokens,
                "finish_reason": getattr(res, "finish_reason", "") or "",
                "model": res.model,
                "sha": _msgs_sha(msgs),
            },
        )

        if action.name == "answer":
            text = action.args["text"]
            aid = _register_asset(task_id, st, text, "answer", "直接回答", step)
            trail(f"第 {step} 步：answer 直接作答（{len(text)} 字）→ {aid}")
            return _deliver(
                task_id, st, budget, policy, side, step=step, asset_id=aid,
                reason=action.args.get("reason") or "直接作答交付",
            )

        if action.name == "propose_plan":
            plan = action.args["plan"]
            ptier = str(action.args.get("tier") or "")
            oct_tier = str((roles.get("oct") or {}).get("tier") or "")
            if ptier:
                if ptier not in registry.tiers:
                    trail(f"第 {step} 步：propose_plan 指定未注册档位 {ptier}，忽略并提交原计划")
                    ledger(step, "plan", ptier, "未注册档位，忽略并用主脑计划", {"tier": ptier, "ok": False})
                elif ptier == oct_tier:
                    trail(f"第 {step} 步：propose_plan 规划档位 {ptier} 与主脑相同，直接提交")
                else:
                    try:
                        pres = complete(
                            registry,
                            ptier,
                            _planner_messages(st, plan),
                            temperature=0.3,
                            enable_thinking=False,
                        )
                    except Exception as e:
                        trail(f"第 {step} 步：规划模型 {ptier} 调用失败（{str(e)[:160]}），改用主脑计划")
                        ledger(
                            step,
                            "plan",
                            ptier,
                            f"失败回退主脑计划: {str(e)[:120]}",
                            {"tier": ptier, "ok": False, "error": str(e)[:600]},
                        )
                    else:
                        account(pres)
                        ptext = (pres.text or "").strip()
                        if ptext:
                            ledger(
                                step,
                                "plan",
                                ptier,
                                f"由规划模型 {ptier} 生成计划（{len(ptext)} 字）",
                                {
                                    "tier": ptier,
                                    "model": pres.model,
                                    "tokens": pres.prompt_tokens + pres.completion_tokens,
                                    "draft_chars": len(plan),
                                },
                            )
                            trail(
                                f"第 {step} 步：propose_plan 由规划模型 {ptier}（{pres.model}）产出计划（{len(ptext)} 字）"
                            )
                            plan = ptext
                        else:
                            trail(f"第 {step} 步：规划模型 {ptier} 输出为空，改用主脑计划")
                            ledger(
                                step,
                                "plan",
                                ptier,
                                "输出为空，改用主脑计划",
                                {"tier": ptier, "ok": False, "model": pres.model},
                            )
            st["plan"] = plan
            pid = _register_asset(task_id, st, plan, "plan", "计划", step)
            trail(f"第 {step} 步：propose_plan 提交计划（{len(plan)} 字）→ {pid}")
            return pause(f"计划确认：\n{plan}", "plan", step, reason="计划对齐")

        if action.name == "spawn_swarm":
            tasks = action.args["tasks"]
            wmsgs = [_subagent_messages(roles, st, t) for t in tasks]
            default_sub = roles["subagent"]["tier"]
            tiers = [
                t["tier"] if t.get("tier") in registry.tiers else default_sub for t in tasks
            ]

            def run_task(t: dict, m: list[dict], tier: str):
                if tier == default_sub:
                    return call("subagent", m, tier, max_tokens=t.get("max_tokens")), ""
                try:
                    return call("subagent", m, tier, max_tokens=t.get("max_tokens")), ""
                except Exception as e:
                    err = f"{type(e).__name__}: {str(e)[:160]}"
                    res2 = call("subagent", m, default_sub, max_tokens=t.get("max_tokens"))
                    return res2, f"档位 {tier} 调用失败（{err}），已回退默认档位 {default_sub}"

            with ThreadPoolExecutor(max_workers=max(1, len(wmsgs))) as ex:
                futs = [ex.submit(run_task, t, m, tier) for t, m, tier in zip(tasks, wmsgs, tiers)]
                pairs = [f.result() for f in futs]
            wres = [p[0] for p in pairs]
            fallbacks = [p[1] for p in pairs]
            made = []
            for t, x, m, tier, fb in zip(tasks, wres, wmsgs, tiers, fallbacks):
                used = x.prompt_tokens + x.completion_tokens
                used_tier = default_sub if fb else tier
                detail_base = {
                    "tokens": used,
                    "model": x.model,
                    "tier": used_tier,
                    "max_tokens": t.get("max_tokens"),
                }
                if fb:
                    detail_base["requested_tier"] = tier
                    detail_base["fallback"] = fb
                if not (x.text or "").strip():
                    ledger(
                        step,
                        "subagent",
                        t["name"],
                        "输出为空，未入库",
                        detail_base,
                    )
                    trail(f"第 {step} 步：子 agent {t['name']} 输出为空，未入库")
                    continue
                digest = ""
                if len(x.text) > _COMPRESS_TRIGGER:
                    digest = compress_text(x.text, step, t["name"])
                meta = {
                    "task": t["task"],
                    "model": x.model,
                    "tier": used_tier,
                    "tokens": used,
                    "prompt_sha": _msgs_sha(m),
                    "max_tokens": t.get("max_tokens"),
                }
                if fb:
                    meta["requested_tier"] = tier
                    meta["fallback"] = fb
                if digest:
                    meta["digest"] = digest
                    meta["chars"] = len(x.text)
                aid = _register_asset(task_id, st, x.text, "subagent", t["name"], step, meta)
                if digest:
                    st.setdefault("digests", {})[aid] = digest
                made.append(f"{t['name']}({aid})")
                ledger(
                    step,
                    "subagent",
                    t["name"],
                    t["task"],
                    {
                        "asset": aid,
                        **detail_base,
                        "compressed": bool(digest),
                    },
                )
                if fb:
                    trail(f"第 {step} 步：子 agent {t['name']} {fb}")
            if made:
                trail(f"第 {step} 步：spawn_swarm 派出 {len(made)} 个子 agent → " + "、".join(made))
            continue

        if action.name == "evaluate":
            known = {a["id"] for a in st.get("artifacts") or []}
            aids = [a for a in action.args["assets"] if a in known]
            if not aids:
                trail(f"第 {step} 步：evaluate 引用素材不在本任务中，未执行")
                ledger(step, "evaluate", "skipped", "素材 id 无效", {"assets": action.args["assets"]})
                continue
            selected = _select_evaluators(policy, eligible, action.args.get("evaluators"))
            round_scores: dict[str, float | None] = {}
            for aid in aids:
                row = store.get_asset(aid) or {}
                judges = evaluator.evaluate(
                    registry,
                    selected,
                    req,
                    store.asset_text(aid),
                    complete=judge_complete,
                    evidence=_evidence(aid, row.get("meta") or {}, st),
                )
                for j in judges:
                    side.submit(
                        store.add_eval, task_id, step, aid, j.dimension, j.model, j.score, j.reason,
                        j.latency_ms, j.tokens,
                    )
                sc = evaluator.aggregate(judges, selected)
                st.setdefault("scores", {})[aid] = {"score": sc, "round": step}
                round_scores[aid] = sc
            summary = "；".join(
                f"{aid}={('%.2f' % sc) if sc is not None else '未出分'}" for aid, sc in round_scores.items()
            )
            ledger(
                step,
                "evaluate",
                summary[:120],
                action.args.get("reason") or "独立评审盲评",
                {"assets": aids, "scores": round_scores, "evaluators": [e["dimension"] for e in selected]},
            )
            trail(f"第 {step} 步：evaluate {len(aids)} 项 → {summary}")
            continue

        if action.name == "ask_user":
            q = action.args["question"]
            opts = action.args.get("options") or []
            rec = action.args.get("recommended") or ""
            trail(f"第 {step} 步：ask_user 请用户介入")
            return pause(q, "ask_user", step, reason=action.args.get("reason") or q[:120], options=opts, recommended=rec)

        if action.name == "use_pattern":
            ref = action.args["pattern"]
            p = store.get_pattern(ref)
            if not p:
                trail(f"第 {step} 步：use_pattern 未找到 {ref}，未切换")
                ledger(step, "use_pattern", "skipped", f"未找到 {ref}", {"pattern": ref})
                continue
            st["pattern"] = {"id": p["id"], "name": p["name"], "version": p["version"]}
            side.submit(store.bump_pattern_hit, p["id"])
            trail(f"第 {step} 步：use_pattern 选用 {p['name']} v{p['version']}（{p['id']}）")
            ledger(
                step,
                "use_pattern",
                p["name"],
                action.args.get("reason") or "选用行为模式",
                {"pattern": p["id"], "version": p["version"]},
            )
            continue

        if action.name == "call":
            cname = action.args["name"]
            cargs = action.args.get("args") or {}
            cap = capabilities.get_capability("component", cname)
            if not cap or cap.get("status") != "active":
                trail(f"第 {step} 步：call {cname} 组件不存在或未启用")
                ledger(step, "call", "skipped", f"组件不可用: {cname}", {"component": cname})
                continue
            arg_keys = sorted(str(k) for k in cargs.keys())[:30]
            try:
                out = invoke.invoke_component(
                    cap,
                    cargs,
                    task_id=task_id,
                    meta_extra={"round": step, "dial": st.get("dial", "")},
                    call_counts=st.setdefault("component_calls", {}),
                    user_id=int(st.get("user_id") or 0),
                )
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
                trail(f"第 {step} 步：call {cap['name']} 失败（{str(e)[:220]}）")
                ledger(
                    step,
                    "call",
                    cap["name"],
                    f"失败: {str(e)[:120]}",
                    {"ok": False, "component": cap["name"], "error": err[:600], "arg_keys": arg_keys},
                )
                continue
            if out.get("asset_id"):
                aid = out["asset_id"]
                media = out.get("media") or {}
                title = media.get("filename") or "媒体素材"
                arts = st.setdefault("artifacts", [])
                if not any(a["id"] == aid for a in arts):
                    arts.append({"id": aid, "kind": "media", "title": title, "round": step})
                summary = f"{media.get('type', 'file')} {media.get('bytes', 0)} 字节"
            else:
                text = out.get("text") or ""
                if not text.strip():
                    text = "（空响应）"
                aid = _register_asset(
                    task_id,
                    st,
                    text,
                    "tool",
                    f"{cap['name']} 结果",
                    step,
                    {
                        "component": cap["name"],
                        "mime": out.get("mime") or "",
                        "http_status": out.get("status"),
                        "duration_ms": out.get("duration_ms"),
                    },
                )
                summary = f"{len(text)} 字"
            trail(f"第 {step} 步：call {cap['name']} → {aid}（{summary}）")
            call_detail = {
                "ok": True,
                "component": cap["name"],
                "asset": aid,
                "arg_keys": arg_keys,
                "duration_ms": out.get("duration_ms"),
            }
            if str(cargs.get("model") or "").strip():
                call_detail["model"] = str(cargs.get("model")).strip()
            ledger(
                step,
                "call",
                cap["name"],
                f"成功 {aid}（{summary}）",
                call_detail,
            )
            continue

        if action.name == "graph":
            gtool = action.args["tool"]
            gargs = action.args.get("args") or {}
            res = graph_tools.run_tool(
                gtool, gargs, owner_id=int(st.get("user_id") or 0), state=st
            )
            if res.get("canvas_id"):
                st["canvas_id"] = res["canvas_id"]
            # 运行产物登记为任务素材，便于后续 deliver / 子任务引用
            if gtool == "run" and res.get("outputs"):
                arts = st.setdefault("artifacts", [])
                existing = {a["id"] for a in arts}
                for o in res["outputs"]:
                    aid = o.get("asset_id")
                    if aid and aid not in existing:
                        kind = "media" if o.get("type") not in ("text", "") else "tool"
                        title = o.get("filename") or f"画布产物 {o.get('node_id') or ''}".strip()
                        arts.append(
                            {"id": aid, "kind": kind, "title": title, "round": step,
                             "canvas": res.get("canvas_id") or ""}
                        )
                        existing.add(aid)
            raw = json.dumps(res, ensure_ascii=False)
            st["graph_result"] = raw if len(raw) <= 20000 else raw[:20000] + "…（截断）"
            ok = bool(res.get("ok"))
            brief = f"{gtool}" + (f" {res.get('canvas_id')}" if res.get("canvas_id") else "")
            if ok:
                if gtool == "run":
                    r = res.get("run") or {}
                    brief += (
                        f" → {r.get('status')} 完成 {r.get('done')}/{r.get('total')}"
                        f" 缓存 {r.get('cached')} 新调用 {r.get('calls')}"
                    )
                elif gtool == "diff":
                    brief += f" → v{res.get('from_version')}→v{res.get('to_version')} {len(res.get('text') or [])} 处改动"
                elif gtool == "export":
                    t = res.get("template") or {}
                    brief += f" → 模板「{t.get('name')}」v{t.get('version')}（{t.get('id')}）"
                elif res.get("created"):
                    brief += f" → 已创建 v{res.get('version')}"
                elif res.get("version") is not None:
                    brief += f" → v{res.get('version')}" + ("" if res.get("changed", True) else "（无变化）")
                vb = res.get("validation") or {}
                if vb and vb.get("ok") is False:
                    brief += f"（校验有 {vb.get('error_count', 0)} 个错误）"
            else:
                brief += f" 未成功：{str(res.get('error') or 'unknown')[:160]}"
            trail(f"第 {step} 步：graph {brief}")
            ledger(
                step,
                "graph",
                gtool,
                brief[:300],
                {
                    "tool": gtool,
                    "ok": ok,
                    "canvas": res.get("canvas_id"),
                    "version": res.get("version"),
                    "error": res.get("error"),
                    "args_keys": sorted(str(k) for k in gargs.keys())[:15],
                },
            )
            continue

        if action.name == "evolve":
            from omni import evolve

            ek = action.args["kind"]
            en = action.args.get("name") or ""
            req_text = action.args.get("request") or ""
            src_aid = action.args.get("asset_id") or ""
            src_text = ""
            if src_aid:
                known = {a["id"] for a in st.get("artifacts") or []}
                if src_aid in known:
                    src_text = store.asset_text(src_aid)
                else:
                    trail(f"第 {step} 步：evolve 引用素材 {src_aid} 不在本任务中，已忽略")
                    src_aid = ""
            if not req_text and not src_text:
                trail(f"第 {step} 步：evolve 缺少生成说明且无有效素材，未执行")
                ledger(step, "evolve", "skipped", "缺少说明且无有效素材", {"kind": ek})
                continue
            if not req_text:
                req_text = f"按素材内容整理为 {ek}"
            try:
                rec = evolve.propose(
                    ek,
                    req_text,
                    name=en,
                    source_text=src_text,
                    registry=registry,
                    complete=judge_complete,
                    tier=roles["subagent"]["tier"],
                    user_id=int(st.get("user_id") or 0),
                )
                trail(f"第 {step} 步：evolve 生成 {rec['kind']} {rec['name']} → {rec['status']}（{rec['id']}）")
                gate_errs = (rec.get("gate") or {}).get("errors") or []
                if gate_errs and rec["status"] == "rejected":
                    trail(f"第 {step} 步：evolve 门禁未过：" + "；".join(str(x)[:80] for x in gate_errs[:3]))
                ledger(
                    step,
                    "evolve",
                    f"{rec['kind']}:{rec['name']}",
                    f"{rec['status']} {rec['id']}",
                    {
                        "id": rec["id"],
                        "kind": rec["kind"],
                        "status": rec["status"],
                        "request": req_text,
                        "asset": src_aid,
                        "gate": rec.get("gate"),
                        "target": rec.get("target"),
                    },
                )
            except Exception as e:
                trail(f"第 {step} 步：evolve 失败（{e}）")
                ledger(step, "evolve", "failed", str(e)[:120], {"kind": ek})
            continue

        # deliver
        aid = action.args.get("asset_id") or ""
        text = action.args.get("text") or ""
        known = {a["id"] for a in _deliverables(st)}
        if aid and aid in known:
            trail(f"第 {step} 步：deliver 交付素材 {aid}")
            return _deliver(
                task_id, st, budget, policy, side, step=step, asset_id=aid,
                reason=action.args.get("reason") or "交付指定素材",
            )
        if text:
            new_id = _register_asset(task_id, st, text, "deliver", "交付文本", step)
            trail(f"第 {step} 步：deliver 直接交出文本（{len(text)} 字）→ {new_id}")
            return _deliver(
                task_id, st, budget, policy, side, step=step, asset_id=new_id,
                reason=action.args.get("reason") or "直接交付文本",
            )
        if not _deliverables(st):
            trail(f"第 {step} 步：deliver 无可用素材，未交付")
            continue
        trail(f"第 {step} 步：deliver 交付当前最佳素材")
        return _deliver(
            task_id, st, budget, policy, side, step=step, reason=action.args.get("reason") or "交付当前最佳素材"
        )


def run(
    requirement: str,
    dial: str = "standard",
    *,
    budget_tokens: int | None = None,
    dispatch: str = "auto",
    pattern: str | None = None,
    agents: int | None = None,
    registry: Registry | None = None,
    policy: dict | None = None,
    roles: dict | None = None,
    complete: Callable = providers.chat,
    async_sidecar: bool = True,
    user_id: int | None = None,
) -> RunResult:
    requirement = (requirement or "").strip()
    if not requirement:
        raise cfg.ConfigError("需求为空")
    dispatch = (dispatch or "auto").strip().lower()
    if dispatch not in ("auto", "single", "swarm"):
        raise cfg.ConfigError(f"未知派发设置 {dispatch}，可选: auto, single, swarm")
    if agents is not None:
        if isinstance(agents, bool) or not isinstance(agents, int) or agents < 0:
            raise cfg.ConfigError("派发人数建议须为非负整数")
        agents = agents or None
    pattern = (pattern or "").strip()

    uid = int(user_id or 0)
    registry = registry or cfg.load_registry(user_id=uid)
    policy = policy if policy is not None else cfg.load_policy()
    roles = roles if roles is not None else cfg.load_roles()
    kernel.validate_policy(policy, registry, roles)

    if dial not in policy["dials"]:
        raise cfg.ConfigError(f"未知档位 {dial}，可选: {', '.join(policy['dials'])}")
    limit = int(budget_tokens) if budget_tokens is not None else int(policy["budget"]["default_tokens"])
    if limit <= 0:
        raise cfg.ConfigError("预算须为正整数")

    store.init_db()
    pat = None
    if pattern:
        pat = store.get_pattern(pattern)
        if not pat:
            raise cfg.ConfigError(f"未知 pattern: {pattern}")
    task_id = "t_" + uuid.uuid4().hex[:10]
    fp = kernel.fingerprint(requirement)
    store.create_task(
        task_id, requirement, fp, dial, budget_tokens=limit, dispatch=dispatch,
        pattern=(pat["name"] if pat else ""), agents=agents, user_id=uid,
    )

    side = Sidecar(async_mode=async_sidecar)
    budget = kernel.Budget(limit_tokens=limit, warn_ratio=float(policy["budget"]["warn_ratio"]))
    canvas_hint = ""
    m = re.search(r"\bcv_[0-9a-f]{10}\b", requirement)
    if m:
        try:
            canvas.get_canvas(m.group(0), uid)
            canvas_hint = m.group(0)
        except Exception:
            canvas_hint = ""
    st: dict = {
        "requirement": requirement,
        "canvas_id": canvas_hint,
        "fingerprint": fp,
        "dial": dial,
        "dispatch": dispatch,
        "agents": agents,
        "pattern": ({"id": pat["id"], "name": pat["name"], "version": pat["version"]} if pat else {}),
        "round": 0,
        "plan": "",
        "req_asset": "",
        "artifacts": [],
        "digests": {},
        "scores": {},
        "trail": [],
        "user_replies": [],
        "parse_fail": 0,
        "pause_kind": "",
        "last_question": "",
        "ask_options": [],
        "ask_recommended": "",
        "user_id": uid,
    }
    try:
        req_asset = store.put_asset(
            requirement, type="text", source="user", state="原始", task_id=task_id,
            meta={"fingerprint": fp}, user_id=uid,
        )
        st["req_asset"] = req_asset
        route_desc = f"orchestrator 自主循环 · 档位 {dial} · 派发倾向 {dispatch}"
        if agents:
            route_desc += f" · 建议 {agents} 人"
        if pat:
            route_desc += f" · pattern {pat['name']} v{pat['version']}"
        side.submit(
            store.add_decision,
            task_id,
            0,
            "route",
            "oct",
            route_desc,
            {
                "dial": dial,
                "budget_tokens": limit,
                "dispatch": dispatch,
                "agents": agents,
                "pattern": pat["name"] if pat else "",
            },
        )
        return _drive(task_id, st, budget, registry, policy, roles, complete, side)
    except Exception as e:
        side.flush()
        store.finish_task(task_id, status="failed", rounds=st.get("round", 0), error=f"{type(e).__name__}: {e}")
        raise


_STOP_WORDS = ("stop", "停止", "放弃", "算了", "结束")

_MUTE_RE = re.compile(
    r"(别再问|别再问我|不要再问|不用再问|以后别问|以后不要再问|以后不用问|不用征求|"
    r"这类.{0,6}(?:直接|不用问|别问|按你)|按你的?判断|你自己判断)"
)


def _record_ask_memory(task_id: str, pend: dict, answer: str) -> None:
    """用户回复后写入主记忆：一条判例；明确表态“别再问”的再记一条禁问项。"""
    q = (pend.get("question") or "").strip()
    if not q:
        return
    about = re.sub(r"^计划确认：\s*", "", q).replace("\n", " ").strip()[:140]
    opts = pend.get("options") or []
    t = store.get_task(task_id) or {}
    uid = int(t.get("user_id") or 0)
    store.add_memory(task_id, "case", about, question=q[:600], options=opts, chosen=answer, user_id=uid)
    if _MUTE_RE.search(answer or ""):
        store.add_memory(task_id, "mute", about, question=q[:600], chosen=answer, user_id=uid)


def resume(
    task_id: str,
    answer: str,
    *,
    registry: Registry | None = None,
    policy: dict | None = None,
    roles: dict | None = None,
    complete: Callable = providers.chat,
    async_sidecar: bool = True,
    user_id: int | None = None,
) -> RunResult:
    answer = (answer or "").strip()
    if not answer:
        raise cfg.ConfigError("回复内容为空")
    answer = answer[:2000]

    policy = policy if policy is not None else cfg.load_policy()
    roles = roles if roles is not None else cfg.load_roles()

    store.init_db()
    t0 = store.get_task(task_id)
    if not t0:
        raise cfg.ConfigError(f"任务不存在: {task_id}")
    uid = int(user_id if user_id is not None else (t0.get("user_id") or 0))
    registry = registry or cfg.load_registry(user_id=uid)
    kernel.validate_policy(policy, registry, roles)
    if not store.claim_waiting(task_id):
        raise cfg.ConfigError("任务不在等待回复状态")
    t = store.get_task(task_id)
    try:
        pend = {
            "question": t0.get("question") or "",
            "options": json.loads(t0.get("options") or "[]"),
            "recommended": t0.get("recommended") or "",
        }
    except (TypeError, ValueError):
        pend = {"question": t0.get("question") or "", "options": [], "recommended": ""}
    cp = json.loads(t.get("checkpoint") or "{}")
    if not cp:
        store.finish_task(task_id, status="failed", error="缺少断点")
        raise cfg.ConfigError("缺少断点")

    st = cp
    st["user_id"] = uid
    budget = kernel.Budget.from_dict(cp.pop("budget", {}))
    pause_kind = st.get("pause_kind") or "ask_user"
    step = int(st.get("round", 0))
    side = Sidecar(async_mode=async_sidecar)

    def ledger(dtype: str, choice: str, reason: str = "", detail: dict | None = None) -> None:
        side.submit(store.add_decision, task_id, step, dtype, choice, reason, detail or {})

    try:
        if answer.lower() in _STOP_WORDS:
            ledger("user_answer", "stop", answer, {"text": answer, "kind": pause_kind})
            st["pause_kind"] = ""
            if _deliverables(st):
                return _deliver(task_id, st, budget, policy, side, step=step, reason="用户停止，交付当前最佳")
            side.flush()
            store.finish_task(task_id, status="done", rounds=step, best_score=None, artifact_asset=None)
            return RunResult(
                task_id=task_id,
                artifact_asset_id=None,
                final_score=None,
                rounds=step,
                artifact_text="",
                dial=st.get("dial", "standard"),
                status="done",
                spent_tokens=budget.spent_tokens,
                budget_tokens=budget.limit_tokens,
            )

        ledger("user_answer", "reply", answer, {"text": answer, "kind": pause_kind})
        _record_ask_memory(task_id, pend, answer)
        st.setdefault("user_replies", []).append({"round": step, "text": answer})
        if pause_kind == "budget" or budget.near_limit():
            old = budget.limit_tokens
            budget.limit_tokens = old * 2
            store.set_budget(task_id, budget.limit_tokens)
            ledger("budget", f"{old} -> {budget.limit_tokens}", "用户回复，参考预算翻倍", {})
        st.pop("budget_grace", None)
        st["pause_kind"] = ""
        st["last_question"] = ""
        st["ask_options"] = []
        st["ask_recommended"] = ""
        return _drive(task_id, st, budget, registry, policy, roles, complete, side)
    except Exception as e:
        side.flush()
        store.finish_task(task_id, status="failed", rounds=st.get("round", 0), error=f"{type(e).__name__}: {e}")
        raise


def _rebuild_state(t: dict) -> dict:
    """旧任务没有落盘断点时，用库里的任务与素材重建最小可继续状态。"""
    arts = []
    for a in store.list_task_assets(t["id"]):
        if a.get("source") == "user":
            continue
        meta = a.get("meta") or {}
        arts.append(
            {
                "id": a["id"],
                "kind": meta.get("kind") or "",
                "title": meta.get("title") or "",
                "round": meta.get("round") or 0,
            }
        )
    pat = store.get_pattern(t.get("pattern") or "") if t.get("pattern") else None
    return {
        "requirement": t["requirement"],
        "canvas_id": "",
        "fingerprint": t.get("fingerprint") or "",
        "dial": t.get("dial") or "standard",
        "dispatch": t.get("dispatch") or "auto",
        "agents": t.get("agents"),
        "pattern": ({"id": pat["id"], "name": pat["name"], "version": pat["version"]} if pat else {}),
        "round": int(t.get("rounds") or 0),
        "plan": "",
        "req_asset": "",
        "artifacts": arts,
        "digests": {},
        "scores": {},
        "trail": [],
        "user_replies": [],
        "parse_fail": 0,
        "pause_kind": "",
        "last_question": "",
        "ask_options": [],
        "ask_recommended": "",
        "user_id": int(t.get("user_id") or 0),
    }


_VAGUE_CONTINUE = {"继续", "继续任务", "接着", "继续执行", "继续吧", "往下", "continue", "goon"}


def continue_task(
    task_id: str,
    message: str,
    *,
    registry: Registry | None = None,
    policy: dict | None = None,
    roles: dict | None = None,
    complete: Callable = providers.chat,
    async_sidecar: bool = True,
    user_id: int | None = None,
) -> RunResult:
    """在已完成任务上继续对话：保留原需求、素材、评分与轨迹，追加用户新指示后重新进入编排循环。"""
    message = (message or "").strip()
    if not message:
        raise cfg.ConfigError("继续内容为空")
    message = message[:2000]

    policy = policy if policy is not None else cfg.load_policy()
    roles = roles if roles is not None else cfg.load_roles()

    store.init_db()
    t = store.get_task(task_id)
    if not t:
        raise cfg.ConfigError(f"任务不存在: {task_id}")
    uid = int(user_id if user_id is not None else (t.get("user_id") or 0))
    registry = registry or cfg.load_registry(user_id=uid)
    kernel.validate_policy(policy, registry, roles)
    if t["status"] == "waiting":
        raise cfg.ConfigError("任务在等待回复，请用 resume 回复")
    if not store.claim_done(task_id):
        raise cfg.ConfigError(f"任务状态为 {t['status']}，仅已完成任务可继续")
    t = store.get_task(task_id)
    cp = json.loads(t.get("checkpoint") or "{}")
    if cp:
        st = cp
        budget = kernel.Budget.from_dict(cp.pop("budget", {}))
        if budget.limit_tokens <= 0:
            budget = kernel.Budget(
                limit_tokens=int(t.get("budget_tokens") or policy["budget"]["default_tokens"]),
                warn_ratio=float(policy["budget"]["warn_ratio"]),
                spent_tokens=int(t.get("spent_tokens") or 0),
            )
    else:
        st = _rebuild_state(t)
        budget = kernel.Budget(
            limit_tokens=int(t.get("budget_tokens") or policy["budget"]["default_tokens"]),
            warn_ratio=float(policy["budget"]["warn_ratio"]),
            spent_tokens=int(t.get("spent_tokens") or 0),
        )

    step = int(st.get("round") or t.get("rounds") or 0)
    vague = re.sub(r"[\s。，,!！?？.~～]+", "", message).lower() in _VAGUE_CONTINUE
    note = message
    if vague:
        note += (
            "（沿用本任务已有素材、结论与上下文继续推进未完成或可改进的部分；"
            "若已无必要继续，直接交付当前最佳素材或说明结论，不要重复原提问。）"
        )
    side = Sidecar(async_mode=async_sidecar)
    try:
        side.submit(
            store.add_decision, task_id, step, "user_answer", "continue", message,
            {"text": message, "kind": "continue"},
        )
        st.setdefault("user_replies", []).append({"round": step, "text": note, "continue": True})
        st["pause_kind"] = ""
        st["last_question"] = ""
        st["parse_fail"] = 0
        st["user_id"] = uid
        st.pop("fail_note", None)
        return _drive(task_id, st, budget, registry, policy, roles, complete, side)
    except Exception as e:
        side.flush()
        store.finish_task(task_id, status="failed", rounds=st.get("round", 0), error=f"{type(e).__name__}: {e}")
        raise
