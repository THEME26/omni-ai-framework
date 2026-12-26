"""命令行入口。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from omni import capabilities, config as cfg
from omni import evolve, invoke, orchestrator, store, workspace


def _setup_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _emit_result(res) -> None:
    if res.status == "waiting":
        print(
            f"任务 {res.task_id} | 待确认 | 轮次 {res.rounds} | "
            f"tokens {res.spent_tokens}/{res.budget_tokens}"
        )
        print(res.question)
        print(f'继续: python -m omni resume {res.task_id} --answer "继续"')
        print(f"停止: python -m omni resume {res.task_id} --answer stop")
        print(f'回复: python -m omni resume {res.task_id} --answer "修改指示"')
        return
    score = f"{res.final_score:.2f}" if res.final_score is not None else "-"
    print(
        f"任务 {res.task_id} | 档位 {res.dial} | 轮次 {res.rounds} | 评分 {score} | "
        f"成品 {res.artifact_asset_id} | tokens {res.spent_tokens}/{res.budget_tokens}"
    )
    print(res.artifact_text)


def cmd_run(args) -> int:
    try:
        res = orchestrator.run(
            args.requirement, args.dial, budget_tokens=args.budget, dispatch=args.dispatch,
            pattern=args.pattern, agents=args.agents,
        )
    except Exception as e:
        print(f"失败: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    _emit_result(res)
    return 0


def cmd_resume(args) -> int:
    answer = args.answer
    if not answer:
        if sys.stdin.isatty():
            answer = input("回复（继续 / 停止 / 修改指示）: ").strip()
        if not answer:
            print("需要 --answer 回复内容", file=sys.stderr)
            return 2
    try:
        res = orchestrator.resume(args.task_id, answer)
    except Exception as e:
        print(f"失败: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    _emit_result(res)
    return 0


def cmd_continue(args) -> int:
    text = args.text
    if not text:
        if sys.stdin.isatty():
            text = input("继续内容（直接回车＝继续推进）: ").strip() or "继续"
        if not text:
            print("需要 --text 继续内容", file=sys.stderr)
            return 2
    try:
        res = orchestrator.continue_task(args.task_id, text)
    except Exception as e:
        print(f"失败: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    _emit_result(res)
    return 0


def _print_agent(res) -> None:
    score = f"{res.final_score:.2f}" if res.final_score is not None else "-"
    if res.status == "waiting":
        print(
            f"\n任务 {res.task_id} | 待确认 | 轮次 {res.rounds} | "
            f"tokens {res.spent_tokens}/{res.budget_tokens}"
        )
        print(res.question)
        return
    print(
        f"\n任务 {res.task_id} | 档位 {res.dial} | 轮次 {res.rounds} | 评分 {score} | "
        f"成品 {res.artifact_asset_id} | tokens {res.spent_tokens}/{res.budget_tokens}"
    )
    print(res.artifact_text)


def _agent_wait(res):
    """等待态就地读回复并 resume，直到任务结束；非交互或空行退出时保留等待断点。"""
    while res.status == "waiting":
        _print_agent(res)
        if not sys.stdin.isatty():
            print(f'任务保持等待：{res.task_id}；回复用 python -m omni resume {res.task_id} --answer "回复"')
            return res
        try:
            reply = input("回复（直接输入；空行退出）> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            print(f"任务保持等待：{res.task_id}")
            return res
        if not reply or reply.lower() in ("exit", "quit", ":q", "退出"):
            print(f"任务保持等待：{res.task_id}")
            return res
        try:
            res = orchestrator.resume(res.task_id, reply)
        except Exception as e:
            print(f"失败: {type(e).__name__}: {e}", file=sys.stderr)
            print(f"任务保持等待：{res.task_id}")
            return res
    return res


def cmd_agent(args) -> int:
    """交互会话：提交需求，等待态就地回复并继续，交付后回到需求输入；空行退出。"""
    store.init_db()
    req = (args.requirement or "").strip()
    while True:
        if not req:
            if not sys.stdin.isatty():
                print("需要需求文本：python -m omni agent \"需求\"，或直接运行进入交互会话", file=sys.stderr)
                return 2
            try:
                req = input("\n需求（回车退出）> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            if not req or req.lower() in ("exit", "quit", ":q", "退出"):
                return 0
        try:
            res = orchestrator.run(
                req, args.dial, budget_tokens=args.budget, dispatch=args.dispatch,
                pattern=args.pattern, agents=args.agents,
            )
        except Exception as e:
            print(f"失败: {type(e).__name__}: {e}", file=sys.stderr)
            if args.requirement:
                return 1
            req = ""
            continue
        final = _agent_wait(res)
        if final.status != "waiting":
            _print_agent(final)
        if args.requirement:
            return 0
        req = ""


def cmd_tasks(args) -> int:
    store.init_db()
    rows = store.list_tasks(args.limit)
    if not rows:
        print("无任务")
        return 0
    for t in rows:
        score = f"{t['best_score']:.2f}" if t["best_score"] is not None else "-"
        excerpt = (t["requirement"] or "").replace("\n", " ")[:36]
        print(
            f"{t['id']}  {t['dial']:<8} {t.get('dispatch') or 'auto':<6} {t['status']:<8} 轮次 {t['rounds']}  评分 {score:<5} "
            f"{t['created_at'][:19]}  {excerpt}"
        )
    return 0


def cmd_show(args) -> int:
    store.init_db()
    t = store.get_task(args.task_id)
    if not t:
        print("任务不存在", file=sys.stderr)
        return 1
    score = f"{t['best_score']:.2f}" if t["best_score"] is not None else "-"
    pat = f" | pattern {t['pattern']}" if t.get("pattern") else ""
    ag = f" | 建议 {t['agents']} 人" if t.get("agents") else ""
    print(
        f"任务 {t['id']} | 档位 {t['dial']} | 派发 {t.get('dispatch') or 'auto'}{ag}{pat} | 状态 {t['status']} | 轮次 {t['rounds']} | 评分 {score} | "
        f"tokens {t.get('spent_tokens') or 0}/{t.get('budget_tokens') or '-'}"
    )
    print(f"需求: {t['requirement']}")
    if t["status"] == "waiting" and t.get("question"):
        print(f"待确认: {t['question']}")
    if t.get("error"):
        print(f"错误: {t['error']}")
    print("\n评估:")
    evals = store.task_evals(t["id"])
    if not evals:
        print("  （无）")
    for e in evals:
        sc = f"{e['score']:.2f}" if e["score"] is not None else "-"
        print(
            f"  r{e['round']} {e['candidate'][-6:]} {e['dimension']:<6} {e['judge'] or '-':<22} "
            f"{sc:>5}  {(e['reason'] or '')[:48]}"
        )
    print("\n决策:")
    for d in store.task_decisions(t["id"]):
        print(f"  r{d['round']} {d['dtype']:<8} {d['choice']} | {d['reason']}")
    if t.get("artifact_asset"):
        print("\n成品:")
        print(store.asset_text(t["artifact_asset"]))
    return 0


def cmd_assets(args) -> int:
    store.init_db()
    rows = store.list_assets(args.limit)
    if not rows:
        print("无素材")
        return 0
    for a in rows:
        print(
            f"{a['id']}  {a['type']:<5} {a['state']:<4} {a['source']:<4} "
            f"sha {a['sha256'][:8]}  parent {a['parent_id'] or '-':<12} task {a['task_id'] or '-'}"
        )
    return 0


def _read_text(path: str) -> str:
    p = Path(path)
    if p.is_dir():
        p = p / "SKILL.md"
    return p.read_text(encoding="utf-8")


def _write_or_print(text: str, out: str | None) -> None:
    if out:
        p = Path(out)
        if p.parent and not p.parent.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        print(f"已写入 {out}")
    else:
        print(text, end="" if text.endswith("\n") else "\n")


def _print_report(rep: dict) -> int:
    for key, label in (("patterns", "pattern"), ("skills", "技能"), ("mcp", "MCP"), ("components", "组件")):
        b = rep.get(key) or {}
        line = f"{label}: 导入 {b.get('imported', 0)}，跳过 {b.get('skipped', 0)}"
        if b.get("renamed"):
            line += "，改名 " + "、".join(b["renamed"])
        if b.get("errors"):
            line += "，失败 " + str(len(b["errors"]))
        print(line)
    for e in rep.get("errors") or []:
        print(f"失败: {e}", file=sys.stderr)
    return 0 if rep.get("ok") else 1


def cmd_export(args) -> int:
    store.init_db()
    kinds = [k.strip() for k in args.kinds.split(",") if k.strip()] if args.kinds else None
    names = [n.strip() for n in args.names.split(",") if n.strip()] if args.names else None
    try:
        bundle = capabilities.export_bundle(kinds=kinds, names=names)
    except KeyError as e:
        print(f"失败: {e}", file=sys.stderr)
        return 1
    text = json.dumps(bundle, ensure_ascii=False, indent=2) + "\n"
    _write_or_print(text, args.out)
    return 0


def cmd_import(args) -> int:
    store.init_db()
    try:
        text = _read_text(args.file)
    except OSError as e:
        print(f"失败: 读取 {args.file}: {e}", file=sys.stderr)
        return 1
    try:
        rep = capabilities.import_text(text, on_conflict=args.on_conflict, source="import")
    except ValueError as e:
        print(f"失败: {e}", file=sys.stderr)
        return 1
    return _print_report(rep)


def cmd_cap_list(args) -> int:
    store.init_db()
    rows = capabilities.list_capabilities(kind=args.kind, limit=args.limit)
    if not rows:
        print("无能力项")
        return 0
    for c in rows:
        print(
            f"{c['id']}  {c['kind']:<9} {c['name']:<24} v{c['version']:<3} {c['status']:<8} "
            f"{c['source']:<6} {c['summary']}"
        )
    return 0


def cmd_cap_show(args) -> int:
    store.init_db()
    c = capabilities.get_capability(args.kind, args.name)
    if not c:
        print("能力项不存在", file=sys.stderr)
        return 1
    print(f"{c['id']}  {c['kind']}  {c['name']}  v{c['version']}  状态 {c['status']}  来源 {c['source']}")
    if c.get("summary"):
        print(f"摘要: {c['summary']}")
    print(json.dumps(c["spec"], ensure_ascii=False, indent=2))
    if c.get("body"):
        print()
        print(c["body"])
    return 0


def cmd_cap_add(args) -> int:
    store.init_db()
    spec_raw = args.spec
    if args.spec_file:
        try:
            spec_raw = Path(args.spec_file).read_text(encoding="utf-8")
        except OSError as e:
            print(f"失败: 读取 {args.spec_file}: {e}", file=sys.stderr)
            return 1
    spec = {}
    if spec_raw:
        try:
            spec = json.loads(spec_raw)
        except json.JSONDecodeError as e:
            print(f"失败: spec 不是合法 JSON: {e}", file=sys.stderr)
            return 1
    body = ""
    if args.file:
        try:
            body = Path(args.file).read_text(encoding="utf-8")
        except OSError as e:
            print(f"失败: 读取 {args.file}: {e}", file=sys.stderr)
            return 1
    elif args.body is not None:
        body = sys.stdin.read() if args.body == "-" else args.body
    try:
        c = capabilities.save_capability(
            args.kind, args.name, summary=args.summary or "", spec=spec, body=body, source="user"
        )
    except ValueError as e:
        print(f"失败: {e}", file=sys.stderr)
        return 1
    print(f"{c['id']}  {c['kind']}  {c['name']}  v{c['version']}")
    return 0


def cmd_cap_remove(args) -> int:
    store.init_db()
    if not capabilities.delete_capability(args.kind, args.name):
        print("能力项不存在", file=sys.stderr)
        return 1
    print("已删除")
    return 0


def cmd_cap_export(args) -> int:
    store.init_db()
    if args.kind == "mcp":
        caps = []
        if args.names:
            for n in args.names:
                c = capabilities.get_capability("mcp", n)
                if not c:
                    print(f"失败: MCP 不存在: {n}", file=sys.stderr)
                    return 1
                caps.append(c)
        else:
            caps = capabilities.list_capabilities(kind="mcp", limit=100000)
        data = capabilities.mcp_to_config(caps)
        _write_or_print(json.dumps(data, ensure_ascii=False, indent=2) + "\n", args.out)
        return 0
    caps = []
    if args.names:
        for n in args.names:
            c = capabilities.get_capability(args.kind, n)
            if not c:
                print(f"失败: 不存在: {n}", file=sys.stderr)
                return 1
            caps.append(c)
    else:
        caps = capabilities.list_capabilities(kind=args.kind, limit=100000)
    if args.kind == "skill" and len(caps) == 1:
        _write_or_print(capabilities.skill_to_markdown(caps[0]), args.out)
        return 0
    if args.kind == "component" and len(caps) == 1:
        c = caps[0]
        obj = {"kind": "component", "name": c["name"], "summary": c["summary"], "spec": c["spec"], "body": c["body"]}
        _write_or_print(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", args.out)
        return 0
    key = {"skill": "skills", "component": "components"}[args.kind]
    bundle = {"omni_bundle": 1, "exported_at": capabilities._now(), "patterns": [], "skills": [], "mcp": [], "components": []}
    bundle[key] = [capabilities._cap_for_export(c) for c in caps]
    _write_or_print(json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", args.out)
    return 0


def cmd_pattern_export(args) -> int:
    store.init_db()
    try:
        items = capabilities.export_patterns(args.names or None)
    except KeyError as e:
        print(f"失败: {e}", file=sys.stderr)
        return 1
    fmt = args.format
    if fmt == "auto":
        fmt = "md" if len(items) == 1 else "json"
    if fmt == "md":
        if len(items) != 1:
            print("失败: markdown 导出仅支持单个 pattern", file=sys.stderr)
            return 1
        _write_or_print(capabilities.pattern_to_markdown(items[0]), args.out)
        return 0
    _write_or_print(json.dumps({"patterns": items}, ensure_ascii=False, indent=2) + "\n", args.out)
    return 0


def cmd_evolve_gen(args) -> int:
    store.init_db()
    try:
        rec = evolve.propose(args.kind, args.request, name=args.name or "", tier=args.tier)
    except Exception as e:
        print(f"失败: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    gate = rec.get("gate") or {}
    print(f"{rec['id']}  {rec['kind']}  {rec['name']}  状态 {rec['status']}")
    if rec.get("summary"):
        print(f"摘要: {rec['summary']}")
    if rec["kind"] == "kernel" and gate.get("changed"):
        print("改动: " + "、".join(str(x) for x in gate["changed"][:12]))
    if gate.get("errors"):
        print("门禁: " + "；".join(str(x) for x in gate["errors"]))
    if rec["status"] == "applied" and rec["kind"] in ("kernel", "pattern"):
        print(f"回滚: python -m omni evolve rollback {rec['id']}")
    return 0


def cmd_evolve_list(args) -> int:
    store.init_db()
    rows = evolve.list_evolutions(args.limit, kind=args.kind or None)
    if not rows:
        print("无进化候选")
        return 0
    for r in rows:
        gate = r.get("gate") or {}
        mark = "通过" if gate.get("ok") else "未过"
        print(
            f"{r['id']}  {r['kind']:<9} {r['name']:<20} {r['status']:<12} 门禁 {mark}  "
            f"{r['created_at'][:19]}  {r['summary']}"
        )
    return 0


def cmd_evolve_show(args) -> int:
    store.init_db()
    rec = evolve.get_evolution(args.id)
    if not rec:
        print("候选不存在", file=sys.stderr)
        return 1
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    return 0


def cmd_evolve_decide(args) -> int:
    store.init_db()
    try:
        if args.evolve_cmd == "approve":
            rec = evolve.approve(args.id)
        elif args.evolve_cmd == "reject":
            rec = evolve.reject(args.id, getattr(args, "reason", "") or "")
        else:
            rec = evolve.rollback(args.id)
    except Exception as e:
        print(f"失败: {e}", file=sys.stderr)
        return 1
    print(f"{rec['id']}  {rec['kind']}  {rec['name']}  状态 {rec['status']}")
    return 0


def cmd_serve(args) -> int:
    from omni import web

    web.serve(args.host, args.port)
    return 0


def _ask_password(prompt: str) -> str:
    import getpass

    return getpass.getpass(prompt)


def cmd_user(args) -> int:
    """账号管理：新增、列出、改密、删除（Web 登录账号）。"""
    from omni import auth

    store.init_db()
    action = args.user_cmd
    try:
        if action == "add":
            pw = args.password
            if not pw:
                if not sys.stdin.isatty():
                    print("非交互模式需要 --password", file=sys.stderr)
                    return 2
                pw = _ask_password("密码（至少 8 位）: ")
                if pw != _ask_password("确认密码: "):
                    print("两次输入不一致", file=sys.stderr)
                    return 2
            u = auth.create_user(args.username, pw, is_admin=args.admin)
            print(f"已创建用户 {u['username']}（id={u['id']}{'，管理员' if u['is_admin'] else ''}）")
        elif action == "list":
            rows = auth.list_users()
            if not rows:
                print("无用户")
            for u in rows:
                print(
                    f"{u['id']}\t{u['username']}\t{'管理员' if u['is_admin'] else '成员'}"
                    f"\tKey {u.get('key_count', 0)} 条\t{u['created_at']}"
                )
        elif action == "passwd":
            row = auth.get_user_row(args.username)
            if not row:
                print(f"用户不存在: {args.username}", file=sys.stderr)
                return 1
            pw = args.password
            if not pw:
                if not sys.stdin.isatty():
                    print("非交互模式需要 --password", file=sys.stderr)
                    return 2
                pw = _ask_password("新密码（至少 8 位）: ")
            auth.set_password(row["id"], pw)
            auth.delete_user_sessions(row["id"])
            print(f"已重置 {row['username']} 的密码，并注销其全部会话")
        elif action == "remove":
            row = auth.get_user_row(args.username)
            if not row:
                print(f"用户不存在: {args.username}", file=sys.stderr)
                return 1
            auth.delete_user(row["id"])
            print(f"已删除用户 {row['username']}（其任务与素材保留）")
    except ValueError as e:
        print(f"失败: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_pattern_list(args) -> int:
    store.init_db()
    rows = store.list_patterns(args.limit)
    if not rows:
        print("无 pattern")
        return 0
    for p in rows:
        print(f"{p['id']}  {p['name']:<18} v{p['version']:<3} 命中 {p['hits']:<3} {p['summary']}")
    return 0


def cmd_pattern_add(args) -> int:
    store.init_db()
    body = None
    if args.file:
        try:
            body = open(args.file, encoding="utf-8").read()
        except OSError as e:
            print(f"失败: 读取文件 {args.file}: {e}", file=sys.stderr)
            return 1
    elif args.body is not None:
        body = sys.stdin.read() if args.body == "-" else args.body
    if not (body or "").strip():
        print("需要 --body 文本 / --body - 读标准输入 / --file 文件", file=sys.stderr)
        return 2
    try:
        p = store.save_pattern(args.name, body, summary=args.summary or "")
    except ValueError as e:
        print(f"失败: {e}", file=sys.stderr)
        return 1
    print(f"{p['id']}  {p['name']} v{p['version']}")
    return 0


def cmd_pattern_show(args) -> int:
    store.init_db()
    p = store.get_pattern(args.name)
    if not p:
        print("pattern 不存在", file=sys.stderr)
        return 1
    print(f"{p['id']}  {p['name']} v{p['version']}  命中 {p['hits']}  来源 {p['source']}  更新 {p['updated_at'][:19]}")
    if p.get("summary"):
        print(f"摘要: {p['summary']}")
    print(p["body"])
    return 0


def cmd_pattern_import(args) -> int:
    store.init_db()
    try:
        text = Path(args.file).read_text(encoding="utf-8")
    except OSError as e:
        print(f"失败: 读取 {args.file}: {e}", file=sys.stderr)
        return 1
    try:
        raw = text.strip()
        try:
            obj = json.loads(raw)
        except Exception:
            obj = None
        if isinstance(obj, dict):
            items = obj.get("patterns") if isinstance(obj.get("patterns"), list) else (
                [obj] if obj.get("name") and obj.get("body") else None
            )
        elif isinstance(obj, list):
            items = obj
        else:
            items = None
        if items is None:
            meta, _ = capabilities.split_frontmatter(raw)
            if "pattern" in meta:
                items = [capabilities.parse_pattern_markdown(raw)]
            else:
                raise ValueError("无法识别的 pattern 导入格式")
        rep = capabilities.import_bundle({"patterns": items}, on_conflict=args.on_conflict, source="import")
    except ValueError as e:
        print(f"失败: {e}", file=sys.stderr)
        return 1
    return _print_report(rep)


def cmd_call(args) -> int:
    store.init_db()
    cap = capabilities.get_capability("component", args.name)
    if not cap:
        print(f"失败: 组件不存在 {args.name}", file=sys.stderr)
        return 1
    raw = (args.args or "{}").strip()
    try:
        if raw.startswith("@"):
            raw = Path(raw[1:]).read_text(encoding="utf-8")
        cargs = json.loads(raw)
        if not isinstance(cargs, dict):
            raise ValueError("args 须为 JSON 对象")
    except (OSError, ValueError) as e:
        print(f"失败: {e}", file=sys.stderr)
        return 2
    try:
        res = invoke.invoke_component(cap, cargs)
    except Exception as e:
        print(f"失败: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    if res.get("asset_id"):
        media = res.get("media") or {}
        print(f"{res['asset_id']}  {media.get('type', '')}  {media.get('filename', '')}  {media.get('bytes', 0)} 字节")
        print(res.get("text") or "")
        return 0
    print(res.get("text") or "")
    return 0


def cmd_workspace(args) -> int:
    try:
        if args.ws_cmd == "list":
            data = workspace.list_dir(args.path or "")
            if not data["entries"]:
                print("空目录")
                return 0
            for e in data["entries"]:
                if e["type"] == "dir":
                    print(f"[目录] {e['name']}/")
                else:
                    print(f"[文件] {e['size']:>10}  {e['name']}")
            return 0
        if args.ws_cmd == "mkdir":
            print(workspace.mkdir(args.path)["path"])
            return 0
        if args.ws_cmd == "put":
            src = Path(args.local)
            if not src.is_file():
                print(f"失败: 文件不存在 {src}", file=sys.stderr)
                return 1
            data = src.read_bytes()
            res = workspace.upload(args.dir, args.name or src.name, data)
            print(f"{res['path']}  {res['size']} 字节")
            return 0
        if args.ws_cmd == "get":
            fpath, name, _mime, size = workspace.file_for_download(args.path)
            out = Path(args.out) if args.out else Path.cwd() / name
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(fpath.read_bytes())
            print(f"{out}  {size} 字节")
            return 0
        if args.ws_cmd == "rm":
            res = workspace.delete(args.path)
            print(f"{res['path']} -> {res['trashed']}")
            return 0
    except workspace.WorkspaceError as e:
        print(f"失败: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"失败: {e}", file=sys.stderr)
        return 1
    return 2


def main(argv: list[str] | None = None) -> int:
    _setup_stdout()
    parser = argparse.ArgumentParser(prog="omni")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="提交需求并执行")
    p_run.add_argument("requirement")
    p_run.add_argument("--dial", default="standard")
    p_run.add_argument("--budget", type=int, default=None, help="token 预算，默认取 policy.budget.default_tokens")
    p_run.add_argument("--dispatch", choices=["auto", "single", "swarm"], default="auto", help="派发建议（非硬约束）")
    p_run.add_argument("--pattern", default=None, help="行为模式 id 或名称")
    p_run.add_argument("--agents", type=int, default=None, help="建议派发的子 agent 数量（建议，非硬约束）")
    p_run.set_defaults(fn=cmd_run)

    p_agent = sub.add_parser("agent", help="交互会话：提交需求，等待确认时就地回复，交付后继续下一条")
    p_agent.add_argument("requirement", nargs="?", default=None)
    p_agent.add_argument("--dial", default="standard")
    p_agent.add_argument("--budget", type=int, default=None, help="token 预算，默认取 policy.budget.default_tokens")
    p_agent.add_argument("--dispatch", choices=["auto", "single", "swarm"], default="auto", help="派发建议（非硬约束）")
    p_agent.add_argument("--pattern", default=None, help="行为模式 id 或名称")
    p_agent.add_argument("--agents", type=int, default=None, help="建议派发的子 agent 数量（建议，非硬约束）")
    p_agent.set_defaults(fn=cmd_agent)

    p_resume = sub.add_parser("resume", help="回复等待确认的任务")
    p_resume.add_argument("task_id")
    p_resume.add_argument("--answer", default=None, help="回复内容：继续 / 停止 / 修改指示")
    p_resume.set_defaults(fn=cmd_resume)

    p_continue = sub.add_parser("continue", help="在已完成任务上继续对话，沿用原任务上下文与素材")
    p_continue.add_argument("task_id")
    p_continue.add_argument("--text", default=None, help="继续指令，缺省为 继续")
    p_continue.set_defaults(fn=cmd_continue)

    p_tasks = sub.add_parser("tasks", help="列出任务")
    p_tasks.add_argument("--limit", type=int, default=30)
    p_tasks.set_defaults(fn=cmd_tasks)

    p_show = sub.add_parser("show", help="查看任务详情")
    p_show.add_argument("task_id")
    p_show.set_defaults(fn=cmd_show)

    p_assets = sub.add_parser("assets", help="列出素材")
    p_assets.add_argument("--limit", type=int, default=50)
    p_assets.set_defaults(fn=cmd_assets)

    p_serve = sub.add_parser("serve", help="启动本地 Web 页面")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8765)
    p_serve.set_defaults(fn=cmd_serve)

    p_user = sub.add_parser("user", help="登录账号管理：新增、列出、改密、删除")
    usub = p_user.add_subparsers(dest="user_cmd", required=True)
    ua = usub.add_parser("add", help="新增用户")
    ua.add_argument("username")
    ua.add_argument("--password", default=None)
    ua.add_argument("--admin", action="store_true", help="设为管理员（可管理用户）")
    ua.set_defaults(fn=cmd_user)
    ul = usub.add_parser("list", help="列出用户")
    ul.set_defaults(fn=cmd_user)
    up = usub.add_parser("passwd", help="重置密码并注销该用户全部会话")
    up.add_argument("username")
    up.add_argument("--password", default=None)
    up.set_defaults(fn=cmd_user)
    ur = usub.add_parser("remove", help="删除用户（其任务与素材保留）")
    ur.add_argument("username")
    ur.set_defaults(fn=cmd_user)

    p_pat = sub.add_parser("pattern", help="行为模式（pattern）管理")
    psub = p_pat.add_subparsers(dest="pattern_cmd", required=True)
    p_pl = psub.add_parser("list", help="列出 pattern")
    p_pl.add_argument("--limit", type=int, default=100)
    p_pl.set_defaults(fn=cmd_pattern_list)
    p_pa = psub.add_parser("add", help="新增或修订 pattern，同名再存版本加 1")
    p_pa.add_argument("name")
    p_pa.add_argument("--summary", default="")
    p_pa.add_argument("--body", default=None, help="pattern 正文；填 - 从标准输入读取")
    p_pa.add_argument("--file", default=None, help="从文件读取正文")
    p_pa.set_defaults(fn=cmd_pattern_add)
    p_ps = psub.add_parser("show", help="查看 pattern 内容")
    p_ps.add_argument("name")
    p_ps.set_defaults(fn=cmd_pattern_show)
    p_pe = psub.add_parser("export", help="导出 pattern（单个默认 markdown，多个或默认 JSON）")
    p_pe.add_argument("names", nargs="*")
    p_pe.add_argument("--out", default=None)
    p_pe.add_argument("--format", choices=["auto", "md", "json"], default="auto")
    p_pe.set_defaults(fn=cmd_pattern_export)
    p_pi = psub.add_parser("import", help="导入 pattern（markdown 带 pattern 头或 JSON）")
    p_pi.add_argument("file")
    p_pi.add_argument("--on-conflict", choices=["skip", "overwrite", "rename"], default="skip")
    p_pi.set_defaults(fn=cmd_pattern_import)

    p_exp = sub.add_parser("export", help="导出能力总包（pattern / skill / mcp / component）")
    p_exp.add_argument("--out", default=None, help="写入文件，缺省打印到标准输出")
    p_exp.add_argument("--kinds", default="pattern,skill,mcp,component")
    p_exp.add_argument("--names", default=None, help="逗号分隔名称过滤")
    p_exp.set_defaults(fn=cmd_export)
    p_imp = sub.add_parser("import", help="导入总包或单文件（自动识别）")
    p_imp.add_argument("file")
    p_imp.add_argument("--on-conflict", choices=["skip", "overwrite", "rename"], default="skip")
    p_imp.set_defaults(fn=cmd_import)

    for kind, label in (("skill", "技能"), ("mcp", "MCP 服务"), ("component", "组件")):
        pk = sub.add_parser(kind, help=f"{label}管理")
        ksub = pk.add_subparsers(dest="cap_cmd", required=True)
        kl = ksub.add_parser("list", help=f"列出{label}")
        kl.add_argument("--limit", type=int, default=200)
        kl.set_defaults(fn=cmd_cap_list, kind=kind)
        ks = ksub.add_parser("show", help=f"查看{label}")
        ks.add_argument("name")
        ks.set_defaults(fn=cmd_cap_show, kind=kind)
        ka = ksub.add_parser("add", help=f"新增或修订{label}")
        ka.add_argument("name")
        ka.add_argument("--summary", default="")
        ka.add_argument("--spec", default="")
        ka.add_argument("--spec-file", default=None)
        ka.add_argument("--body", default=None, help="正文；填 - 从标准输入读取")
        ka.add_argument("--file", default=None, help="从文件读取正文")
        ka.set_defaults(fn=cmd_cap_add, kind=kind)
        kr = ksub.add_parser("remove", help=f"删除{label}")
        kr.add_argument("name")
        kr.set_defaults(fn=cmd_cap_remove, kind=kind)
        ke = ksub.add_parser("export", help=f"导出{label}")
        ke.add_argument("names", nargs="*")
        ke.add_argument("--out", default=None)
        ke.set_defaults(fn=cmd_cap_export, kind=kind)
        ki = ksub.add_parser("import", help=f"导入{label}文件")
        ki.add_argument("file")
        ki.add_argument("--on-conflict", choices=["skip", "overwrite", "rename"], default="skip")
        ki.set_defaults(fn=cmd_import, kind=kind)

    p_evo = sub.add_parser("evolve", help="自我进化：生成技能 / MCP / 组件 / pattern 候选，源码级在 fork 内修改并合并")
    evsub = p_evo.add_subparsers(dest="evolve_cmd", required=True)
    eg = evsub.add_parser("gen", help="生成候选并过门禁")
    eg.add_argument("kind", choices=["skill", "mcp", "component", "pattern", "kernel"])
    eg.add_argument("request")
    eg.add_argument("--name", default="")
    eg.add_argument("--tier", default="mid")
    eg.set_defaults(fn=cmd_evolve_gen)
    el = evsub.add_parser("list", help="列出进化候选")
    el.add_argument("--limit", type=int, default=50)
    el.add_argument("--kind", default=None)
    el.set_defaults(fn=cmd_evolve_list)
    es = evsub.add_parser("show", help="查看候选详情")
    es.add_argument("id")
    es.set_defaults(fn=cmd_evolve_show)
    ea = evsub.add_parser("approve", help="旧内核待批候选的批准入口（现流程门禁通过即合并）")
    ea.add_argument("id")
    ea.set_defaults(fn=cmd_evolve_decide, evolve_cmd="approve")
    ej = evsub.add_parser("reject", help="拒绝候选或丢弃进行中的 fork")
    ej.add_argument("id")
    ej.add_argument("--reason", default="")
    ej.set_defaults(fn=cmd_evolve_decide, evolve_cmd="reject")
    er = evsub.add_parser("rollback", help="回滚已生效的 kernel 或 pattern 候选")
    er.add_argument("id")
    er.set_defaults(fn=cmd_evolve_decide, evolve_cmd="rollback")

    p_call = sub.add_parser("call", help="调用已注册组件（http / command / prompt）")
    p_call.add_argument("name", help="组件名称或 id")
    p_call.add_argument("--args", default="{}", help="JSON 对象参数，或 @文件路径")
    p_call.set_defaults(fn=cmd_call)

    p_ws = sub.add_parser("workspace", help="工作目录：上传、下载、建目录")
    wsub = p_ws.add_subparsers(dest="ws_cmd", required=True)
    wl = wsub.add_parser("list", help="列出目录")
    wl.add_argument("path", nargs="?", default="")
    wl.set_defaults(fn=cmd_workspace)
    wm = wsub.add_parser("mkdir", help="新建目录")
    wm.add_argument("path")
    wm.set_defaults(fn=cmd_workspace)
    wp = wsub.add_parser("put", help="上传本地文件到工作目录")
    wp.add_argument("local")
    wp.add_argument("--dir", default="")
    wp.add_argument("--name", default="")
    wp.set_defaults(fn=cmd_workspace)
    wg = wsub.add_parser("get", help="从工作目录下载文件")
    wg.add_argument("path")
    wg.add_argument("--out", default=None)
    wg.set_defaults(fn=cmd_workspace)
    wr = wsub.add_parser("rm", help="删除文件或目录（移入 .trash）")
    wr.add_argument("path")
    wr.set_defaults(fn=cmd_workspace)

    args = parser.parse_args(argv)
    return args.fn(args)
