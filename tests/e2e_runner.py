"""端到端回归脚本。

默认跑离线场景（脚本化模型输出，不联网，使用临时库）：
    python tests/e2e_runner.py
跑真实 API 冒烟（写入项目 data/omni.db）：
    python tests/e2e_runner.py --live
只跑指定用例（自动带上依赖）：
    python tests/e2e_runner.py O3_memory_carry_over
    python tests/e2e_runner.py --live L1_quick_direct L4_long_compress
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from omni import config as cfg  # noqa: E402
from omni import orchestrator, providers, store  # noqa: E402
from omni.config import ModelSpec, Registry  # noqa: E402

CASES_PATH = Path(__file__).resolve().parent / "e2e_cases.json"
_ASSET_RE = re.compile(r"a_[0-9a-f]{10}")
_ASSET_PH = re.compile(r"\{\{asset:(-?\d+)\}\}")

FAKE_REG = Registry(
    tiers={
        "strong": ModelSpec("strong", "fake", "m-strong"),
        "mid": ModelSpec("mid", "fake", "m-mid"),
        "weak": ModelSpec("weak", "fake", "m-weak"),
    },
    providers={"fake": {"base_url": "http://127.0.0.1:1", "api_key_env": ""}},
)


def _setup_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _resolve(obj, msg: str):
    if isinstance(obj, str):

        def repl(m):
            idx = int(m.group(1))
            ids = _ASSET_RE.findall(msg)
            if not -len(ids) <= idx < len(ids):
                raise RuntimeError(f"占位符 asset:{idx} 无对应素材（当前 {len(ids)} 个）")
            return ids[idx]

        return _ASSET_PH.sub(repl, obj)
    if isinstance(obj, dict):
        return {k: _resolve(v, msg) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve(v, msg) for v in obj]
    return obj


class ScriptedComplete:
    """按系统提示路由：oct 回放脚本动作，评审返回脚本分数，子 agent 返回模板文本。"""

    def __init__(self, script: dict):
        self.actions = list(script.get("oct") or [])
        self.scores = list(script.get("judge_scores") or [8.0])
        self.subagent_reply = script.get("subagent_reply")
        self.compress_reply = script.get("compress_reply", "压缩摘要：保留核心要点。")
        self.calls: list[str] = []
        self.oct_users: list[str] = []
        self.judge_users: list[str] = []
        self.subagent_users: list[str] = []
        self.compress_users: list[str] = []
        self.oct_i = 0
        self.judge_i = 0

    def _oct(self, content: str) -> str:
        if not self.actions:
            raise RuntimeError("脚本缺少 oct 动作")
        a = self.actions[min(self.oct_i, len(self.actions) - 1)]
        self.oct_i += 1
        a = _resolve(a, content)
        return a if isinstance(a, str) else json.dumps(a, ensure_ascii=False)

    def _judge(self) -> str:
        s = self.scores[min(self.judge_i, len(self.scores) - 1)]
        self.judge_i += 1
        if isinstance(s, dict):
            score, reason = s.get("score"), s.get("reason", "")
        else:
            score, reason = s, "符合"
        return json.dumps({"score": score, "reason": reason}, ensure_ascii=False)

    def _subagent(self, content: str) -> str:
        m = re.search(r"你的任务：([^\n]*)", content)
        name = m.group(1).strip() if m else ""
        spec = self.subagent_reply
        if spec is None:
            text = "{{task_name}}的成果"
        elif isinstance(spec, str):
            text = spec
        elif isinstance(spec, dict) and "repeat" in spec:
            text = str(spec["repeat"]) * int(spec.get("times", 1))
        elif isinstance(spec, dict) and "by_task" in spec:
            table = spec["by_task"] or {}
            text = str(table.get(name, table.get("*", "{{task_name}}的成果")))
        else:
            text = str(spec)
        return text.replace("{{task_name}}", name)

    def __call__(self, registry, tier, messages, temperature=0.7, **kw):
        system = messages[0]["content"]
        content = messages[1]["content"]
        if "orchestrator（oct）" in system:
            self.calls.append("oct")
            self.oct_users.append(content)
            text = self._oct(content)
        elif "独立评审" in system:
            self.calls.append("judge")
            self.judge_users.append(content)
            text = self._judge()
        elif "子 agent" in system:
            self.calls.append("subagent")
            self.subagent_users.append(content)
            text = self._subagent(content)
        elif "压缩器" in system:
            self.calls.append("compress")
            self.compress_users.append(content)
            text = self.compress_reply
        else:
            self.calls.append("other")
            text = "其他"
        return providers.ChatResult(
            text=text, model=f"fake/{tier}", prompt_tokens=10, completion_tokens=5, latency_ms=1
        )


def _pause_kind(res) -> str:
    q = res.question or ""
    if q.startswith("计划确认"):
        return "plan"
    if q.startswith("预算提示"):
        return "budget"
    return "ask_user"


def _run_offline(case: dict, policy: dict, roles: dict) -> dict:
    fake = ScriptedComplete(case.get("script") or {})
    res = orchestrator.run(
        case["requirement"],
        case.get("dial", "quick"),
        budget_tokens=case.get("budget_tokens"),
        dispatch=case.get("dispatch", "auto"),
        registry=FAKE_REG,
        policy=policy,
        roles=roles,
        complete=fake,
        async_sidecar=False,
    )
    pauses: list[str] = []
    resumes = list(case.get("resumes") or [])
    while res.status == "waiting" and resumes:
        pauses.append(_pause_kind(res))
        answer = resumes.pop(0)
        res = orchestrator.resume(
            res.task_id,
            answer,
            registry=FAKE_REG,
            policy=policy,
            roles=roles,
            complete=fake,
            async_sidecar=False,
        )
    if res.status == "waiting":
        pauses.append(_pause_kind(res))
    return {"res": res, "pauses": pauses, "fake": fake}


def _run_live(case: dict, policy: dict, roles: dict, registry: Registry) -> dict:
    res = orchestrator.run(
        case["requirement"],
        case.get("dial", "quick"),
        budget_tokens=case.get("budget_tokens"),
        dispatch=case.get("dispatch", "auto"),
        registry=registry,
        policy=policy,
        roles=roles,
        async_sidecar=False,
    )
    pauses: list[str] = []
    max_resumes = int(case.get("max_resumes", 4))
    while res.status == "waiting" and len(pauses) < max_resumes:
        kind = _pause_kind(res)
        pauses.append(kind)
        if kind == "plan":
            answer = "按计划继续"
        elif kind == "budget":
            answer = "继续，控制篇幅并尽快交付"
        else:
            answer = "按你的判断继续"
        res = orchestrator.resume(
            res.task_id,
            answer,
            registry=registry,
            policy=policy,
            roles=roles,
            async_sidecar=False,
        )
    if res.status == "waiting":
        pauses.append(_pause_kind(res))
    return {"res": res, "pauses": pauses, "fake": None}


def _subagent_count(task_id: str) -> int:
    return sum(
        1
        for d in store.task_decisions(task_id)
        if d["dtype"] == "subagent" and (d.get("detail") or {}).get("asset")
    )


def _compress_count(task_id: str) -> int:
    return sum(
        1
        for d in store.task_decisions(task_id)
        if d["dtype"] == "compress" and "chars" in (d.get("detail") or {})
    )


def _check(case: dict, obs: dict) -> list[str]:
    a = case.get("assertions") or {}
    res = obs["res"]
    fake = obs.get("fake")
    errs: list[str] = []

    def want(cond: bool, msg: str) -> None:
        if not cond:
            errs.append(msg)

    tid = res.task_id
    score = res.final_score
    text = res.artifact_text or ""
    asset = store.get_asset(res.artifact_asset_id) if res.artifact_asset_id else None

    if "status" in a:
        want(res.status == a["status"], f"status={res.status}，期望 {a['status']}")
    if "pauses" in a:
        want(obs["pauses"] == a["pauses"], f"暂停序列={obs['pauses']}，期望 {a['pauses']}")
    if "pause_kinds_allowed" in a:
        bad = [k for k in obs["pauses"] if k not in a["pause_kinds_allowed"]]
        want(not bad, f"出现未允许的暂停类型 {bad}")
    if "rounds" in a:
        want(res.rounds == a["rounds"], f"rounds={res.rounds}，期望 {a['rounds']}")
    if "min_rounds" in a:
        want(res.rounds >= a["min_rounds"], f"rounds={res.rounds} < {a['min_rounds']}")
    if "max_rounds" in a:
        want(res.rounds <= a["max_rounds"], f"rounds={res.rounds} > {a['max_rounds']}")
    if "min_chars" in a:
        want(len(text) >= a["min_chars"], f"成品 {len(text)} 字 < {a['min_chars']}")
    if "max_chars" in a:
        want(len(text) <= a["max_chars"], f"成品 {len(text)} 字 > {a['max_chars']}")
    if "min_score" in a:
        want(score is not None and score >= a["min_score"], f"评分 {score} < {a['min_score']}")
    if "max_score" in a:
        want(score is not None and score <= a["max_score"], f"评分 {score} > {a['max_score']}")
    if "exact_score" in a:
        want(
            score is not None and abs(score - a["exact_score"]) < 1e-6,
            f"评分 {score}，期望 {a['exact_score']}",
        )
    if "final_state" in a:
        got = asset["state"] if asset else None
        want(got == a["final_state"], f"成品状态={got}，期望 {a['final_state']}")
    if "artifact_equals" in a:
        want(text == a["artifact_equals"], f"成品文本={text[:60]!r}，期望 {a['artifact_equals'][:60]!r}")
    if "artifact_contains" in a:
        for s in a["artifact_contains"]:
            want(s in text, f"成品缺少 {s!r}")

    sub_n = _subagent_count(tid)
    if "min_subagents" in a:
        want(sub_n >= a["min_subagents"], f"成功子 agent={sub_n} < {a['min_subagents']}")
    if "max_subagents" in a:
        want(sub_n <= a["max_subagents"], f"成功子 agent={sub_n} > {a['max_subagents']}")
    eval_n = len(store.task_evals(tid))
    if "min_evals" in a:
        want(eval_n >= a["min_evals"], f"评审记录={eval_n} < {a['min_evals']}")
    comp_n = _compress_count(tid)
    if "min_compresses" in a:
        want(comp_n >= a["min_compresses"], f"压缩次数={comp_n} < {a['min_compresses']}")
    if "budget_final" in a:
        want(res.budget_tokens == a["budget_final"], f"最终预算={res.budget_tokens}，期望 {a['budget_final']}")
    if "meta_digest_contains" in a:
        dg = ((asset or {}).get("meta") or {}).get("digest") or ""
        want(a["meta_digest_contains"] in dg, f"素材摘要={dg[:40]!r} 缺少 {a['meta_digest_contains']!r}")
    if "memory_min" in a:
        n = len(store.list_memory(200))
        want(n >= a["memory_min"], f"主记忆={n} 条 < {a['memory_min']}")
    if "memory_chosen_contains" in a:
        chosen = [m.get("chosen") or "" for m in store.list_memory(200)]
        want(
            any(a["memory_chosen_contains"] in c for c in chosen),
            f"主记忆缺少选择 {a['memory_chosen_contains']!r}",
        )
    if fake is not None:
        if "oct_prompt_contains" in a:
            last = fake.oct_users[-1] if fake.oct_users else ""
            for s in a["oct_prompt_contains"]:
                want(s in last, f"最后一次 oct 提示缺少 {s!r}")
        if "subagent_prompt_contains" in a:
            joined = "\n".join(fake.subagent_users)
            for s in a["subagent_prompt_contains"]:
                want(s in joined, f"子 agent 提示缺少 {s!r}")
    return errs


def _select(items: list[dict], ids: list[str], include_opt_in: bool) -> tuple[list[dict], list[str]]:
    if not ids:
        return [c for c in items if include_opt_in or not c.get("opt_in")], []
    by_id = {c["id"]: c for c in items}
    missing = [i for i in ids if i not in by_id]
    sel = {i for i in ids if i in by_id}
    changed = True
    while changed:
        changed = False
        for cid in list(sel):
            for dep in by_id[cid].get("depends_on") or []:
                if dep not in sel and dep in by_id:
                    sel.add(dep)
                    changed = True
    return [c for c in items if c["id"] in sel], missing


def _fmt_obs(obs: dict) -> str:
    res = obs["res"]
    score = f"{res.final_score:.2f}" if res.final_score is not None else "-"
    return (
        f"rounds={res.rounds} score={score} chars={len(res.artifact_text or '')} "
        f"tokens={res.spent_tokens}/{res.budget_tokens} pauses={obs['pauses'] or '-'}"
    )


def main(argv: list[str] | None = None) -> int:
    _setup_stdout()
    ap = argparse.ArgumentParser(description="omni 端到端回归")
    ap.add_argument("ids", nargs="*", help="只跑指定用例 id；离线模式会自动带上依赖")
    ap.add_argument("--live", action="store_true", help="调用真实 API（写入项目 data 目录）")
    ap.add_argument("--all-live", action="store_true", help="包含 opt_in 的真实用例")
    args = ap.parse_args(argv)

    data = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    policy = cfg.load_policy()
    roles = cfg.load_roles()
    passed = failed = 0
    t0 = time.time()

    if args.live:
        cases, missing = _select(data.get("live") or [], args.ids, args.all_live or bool(args.ids))
        if missing:
            print("未知用例: " + ", ".join(missing))
            return 2
        registry = cfg.load_registry()
        print(f"真实 API 冒烟：{len(cases)} 个用例")
        for case in cases:
            try:
                obs = _run_live(case, policy, roles, registry)
                errs = _check(case, obs)
            except Exception as e:
                obs, errs = None, [f"执行异常: {type(e).__name__}: {e}"]
            if errs:
                failed += 1
                print(f"[FAIL] {case['id']} {case.get('name', '')}")
                for e in errs:
                    print(f"       - {e}")
            else:
                passed += 1
                print(f"[PASS] {case['id']} {case.get('name', '')} | {_fmt_obs(obs)}")
        print(f"\n结果：{passed} 通过，{failed} 失败，耗时 {time.time() - t0:.1f}s")
        return 1 if failed else 0

    cases, missing = _select(data.get("offline") or [], args.ids, True)
    if missing:
        print("未知用例: " + ", ".join(missing))
        return 2
    tmp = Path(tempfile.mkdtemp(prefix="omni_e2e_"))
    old = (cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR)
    cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR = tmp, tmp / "e2e.db", tmp / "blobs"
    try:
        print(f"离线回归：{len(cases)} 个用例（临时库，不联网）")
        for case in cases:
            try:
                obs = _run_offline(case, policy, roles)
                errs = _check(case, obs)
            except Exception as e:
                obs, errs = None, [f"执行异常: {type(e).__name__}: {e}"]
            if errs:
                failed += 1
                print(f"[FAIL] {case['id']} {case.get('name', '')}")
                for e in errs:
                    print(f"       - {e}")
            else:
                passed += 1
                print(f"[PASS] {case['id']} {case.get('name', '')} | {_fmt_obs(obs)}")
    finally:
        cfg.DATA_DIR, cfg.DB_PATH, cfg.BLOB_DIR = old
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n结果：{passed} 通过，{failed} 失败，耗时 {time.time() - t0:.1f}s")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
