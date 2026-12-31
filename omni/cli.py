"""命令行入口。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from omni import capabilities, config as cfg
from omni import collect, evolve, feed, intel, invoke, orchestrator, store, tokens, workspace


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


def _resolve_owner(ref, *, default: int = 0) -> int:
    """把 --owner（用户名或数字 id）解析为用户 id；未给出时用 default。"""
    if ref in (None, ""):
        return int(default)
    from omni import auth

    s = str(ref).strip()
    if s.isdigit():
        return int(s)
    row = auth.get_user_row(s)
    if not row:
        raise ValueError(f"用户不存在: {s}")
    return int(row["id"])


def _owner_arg(args) -> int | None:
    """查看/修改类命令的归属过滤：未传 --owner 返回 None（不校验归属）。"""
    return _resolve_owner(getattr(args, "owner", None), default=0) if getattr(args, "owner", None) not in (None, "") else None


def _print_findings(findings) -> None:
    for f in findings:
        loc = f.get("node") or f.get("edge") or f.get("group") or ""
        extra = f" @{loc}" if loc else ""
        print(f"  [{f['level']}] {f['code']}{extra}  {f['message']}")


def _print_canvas(cv: dict, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(cv, ensure_ascii=False, indent=2))
        return
    line = f"画布 {cv['id']}  v{cv['version']}  {cv['title']}  (owner={cv['owner_id']}"
    if cv.get("contract_id"):
        line += f"，契约={cv['contract_id']}@{cv.get('contract_version')}"
    if cv.get("template_id"):
        line += f"，模板={cv['template_id']}@{cv.get('template_version')}"
    print(line + ")")
    g = cv.get("graph") or {"nodes": [], "edges": [], "groups": []}
    print(f"节点 {len(g['nodes'])}，连线 {len(g['edges'])}，节点组 {len(g['groups'])}")
    val = cv.get("validation")
    if val:
        st = val.get("stats") or {}
        print(f"校验：{'通过' if val.get('ok') else '未通过'}（错误 {st.get('errors', 0)}，提示 {st.get('warnings', 0)}）")
        _print_findings(val.get("findings") or [])


def cmd_canvas(args) -> int:
    """节点画布：创建、查看、校验、版本与回滚。"""
    from omni import canvas

    store.init_db()
    action = args.canvas_cmd
    try:
        if action == "new":
            owner = _resolve_owner(getattr(args, "owner", None), default=0)
            title = args.title or ""
            if args.template:
                values = {}
                for item in args.param or []:
                    if "=" not in item:
                        raise canvas.CanvasError(f"--param 需要 key=value 形式: {item}")
                    k, v = item.split("=", 1)
                    values[k.strip()] = v
                res = canvas.instantiate_template(args.template, values, owner_id=owner or None)
                if not res["validation"]["ok"]:
                    msgs = "；".join(f["message"] for f in res["validation"]["findings"] if f["level"] == "error")
                    raise canvas.CanvasError("模板实例化校验未通过: " + msgs)
                cv = canvas.new_canvas(
                    owner,
                    title or res["template"]["name"],
                    res["graph"],
                    contract_id=args.contract or "",
                    template=res["template"],
                    note=args.note or "",
                    source="template",
                    require_valid=args.require_valid,
                )
            else:
                graph = json.loads(_read_text(args.graph)) if args.graph else None
                cv = canvas.new_canvas(
                    owner,
                    title or "未命名画布",
                    graph,
                    contract_id=args.contract or "",
                    note=args.note or "",
                    require_valid=args.require_valid,
                )
            _print_canvas(cv, args.json)
            return 0

        if action == "list":
            rows = canvas.list_canvases(_owner_arg(args), args.limit)
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
                return 0
            if not rows:
                print("无画布")
                return 0
            for r in rows:
                print(f"{r['id']}\tv{r['version']}\t{r['title']}\towner={r['owner_id']}\t{r['updated_at']}")
            return 0

        if action == "show":
            oid = _owner_arg(args)
            cv = canvas.get_canvas(args.canvas_id, oid, version=args.version)
            cv["validation"] = canvas.canvas_validation(args.canvas_id, owner_id=oid, version=args.version)
            _print_canvas(cv, args.json)
            return 0

        if action == "validate":
            oid = _owner_arg(args)
            if args.graph:
                graph = json.loads(_read_text(args.graph))
                val = canvas.validate_graph(graph, owner_id=oid, contract=args.contract or None)
            elif args.canvas_id:
                val = canvas.canvas_validation(
                    args.canvas_id, owner_id=oid, version=args.version, contract=args.contract or None
                )
            else:
                print("需要 canvas_id 或 --graph FILE", file=sys.stderr)
                return 2
            if args.json:
                print(json.dumps(val, ensure_ascii=False, indent=2))
            else:
                st = val.get("stats") or {}
                print(f"校验：{'通过' if val.get('ok') else '未通过'}（错误 {st.get('errors', 0)}，提示 {st.get('warnings', 0)}）")
                _print_findings(val.get("findings") or [])
            return 0 if val.get("ok") else 1

        if action == "set":
            oid = _owner_arg(args)
            graph = json.loads(_read_text(args.graph))
            cv = canvas.update_graph(
                args.canvas_id, oid, graph, expected_version=args.expected_version, note=args.note or ""
            )
            _print_canvas(cv, args.json)
            return 0

        if action == "versions":
            rows = canvas.versions(args.canvas_id, _owner_arg(args))
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
                return 0
            for r in rows:
                label = f"  [{r['label']}]" if r.get("label") else ""
                print(f"v{r['version']}\t{r['source']}\t{r['created_at']}{label}\t{r.get('note') or ''}")
            return 0

        if action == "rollback":
            cv = canvas.rollback(args.canvas_id, _owner_arg(args), args.version, note=args.note or "")
            _print_canvas(cv, args.json)
            return 0

        if action == "label":
            canvas.label_version(args.canvas_id, _owner_arg(args), args.version, args.label)
            print(f"已把 {args.canvas_id} v{args.version} 命名为「{args.label}」")
            return 0

        if action == "delete":
            canvas.delete_canvas(args.canvas_id, _owner_arg(args))
            print(f"已删除画布 {args.canvas_id}")
            return 0

        if action == "plan":
            from omni import graph_runner

            plan = graph_runner.plan_run(
                args.canvas_id, _owner_arg(args) or 0, scope=args.scope, node_ids=args.node or None
            )
            if args.json:
                print(json.dumps(plan, ensure_ascii=False, indent=2))
                return 0
            print(f"范围 {plan['scope']}：待执行 {len(plan['targets'])} 个，跳过 {len(plan['skipped'])} 个")
            for nid in plan["dirty"]:
                print(f"  待重跑 {nid}\t{plan['dirty_reasons'].get(nid, '')}")
            for i, layer in enumerate(plan["layers"], 1):
                print(f"  第 {i} 层: {', '.join(layer)}")
            return 0

        if action == "run":
            from omni import graph_runner

            owner = _owner_arg(args) or 0
            force = True if args.force else list(args.force_node or [])
            try:
                res = graph_runner.run_canvas(
                    args.canvas_id,
                    owner,
                    scope=args.scope,
                    node_ids=args.node or None,
                    force=force,
                    workers=args.workers,
                    max_calls=args.max_calls,
                    budget_tokens=args.budget_tokens,
                    version=args.version,
                )
            except graph_runner.CanvasValidationError as e:
                if args.json and e.validation:
                    print(json.dumps(e.validation, ensure_ascii=False, indent=2))
                else:
                    print(f"失败: {e}", file=sys.stderr)
                    if e.validation:
                        _print_findings(e.validation.get("findings") or [])
                return 1
            run = res["run"]
            nodes = graph_runner.get_run(args.canvas_id, run["run_id"], owner)["nodes"]
            if args.json:
                print(
                    json.dumps({"run": run, "nodes": nodes, "plan": res["plan"]}, ensure_ascii=False, indent=2)
                )
            else:
                print(
                    f"运行 {run['run_id']}：{run['status']}（完成 {run['done']}，缓存 {run['cached']}，"
                    f"失败 {run['errors']}，阻断 {run['blocked']}，调用 {run['calls']}）"
                )
                for n in nodes:
                    tag = "缓存命中" if n["cache_hit"] else n["status"]
                    extra = ("  " + n["error"][:160]) if n.get("error") else ""
                    aids = ",".join(n.get("asset_ids") or [])
                    print(f"  {n['node_id']}\t{tag}\t{aids}{extra}")
            return 0 if run["status"] == "done" else 1

        if action == "apply":
            raw = json.loads(_read_text(args.ops))
            ops = raw.get("ops") if isinstance(raw, dict) and "ops" in raw else raw
            res = canvas.apply_ops(
                args.canvas_id,
                _owner_arg(args),
                args.expected_version,
                ops,
                note=args.note or "",
                source="human",
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(f"已应用 {res.get('applied', 0)} 个操作，{'生成新版本 v' + str(res['version']) if res.get('changed') else '无变化'}")
                _print_findings((res.get("validation") or {}).get("findings") or [])
            return 0

        if action == "contracts":
            rows = canvas.list_contracts()
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
                return 0
            for r in rows:
                print(f"{r['id']}@{r['version']}\t{r['name']}\t规则 {r['rules']} 条\t{r['source']}")
            return 0
    except canvas.CanvasError as e:
        print(f"失败: {e}", file=sys.stderr)
        return 1
    except json.JSONDecodeError as e:
        print(f"JSON 解析失败: {e}", file=sys.stderr)
        return 2
    except ValueError as e:
        print(f"失败: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"失败: {e}", file=sys.stderr)
        return 1
    return 2


def cmd_template(args) -> int:
    """模板库：列表、查看、校验、保存。"""
    from omni import canvas

    store.init_db()
    action = args.tpl_cmd
    try:
        if action == "list":
            rows = canvas.list_templates(
                owner_id=_owner_arg(args), kind=args.kind or None, scope=args.scope or None
            )
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
                return 0
            if not rows:
                print("无模板")
                return 0
            for r in rows:
                print(f"{r['id']}\tv{r['version']}\t{r['kind']}\t{r['scope']}\t{r['name']}")
            return 0

        if action == "show":
            t = canvas.get_template(args.ref, owner_id=_owner_arg(args), version=args.version)
            if not t:
                print(f"模板不存在: {args.ref}", file=sys.stderr)
                return 1
            if args.json:
                print(json.dumps(t, ensure_ascii=False, indent=2))
                return 0
            print(f"{t['id']}  v{t['version']}  [{t['scope']}/{t['kind']}]  {t['name']}")
            if t.get("description"):
                print(t["description"])
            print(f"参数 {len(t['params_schema'])} 个，节点 {len(t['graph']['nodes'])}，能力: {', '.join(t['capabilities']) or '-'}")
            for p in t["params_schema"]:
                req = "必填" if p.get("required") else "可选"
                dft = f"  默认={json.dumps(p['default'], ensure_ascii=False)}" if "default" in p else ""
                print(f"  - {p['name']} ({p['type']}, {req}){dft}  {p.get('description') or ''}")
            return 0

        if action == "validate":
            raw = json.loads(_read_text(args.file))
            res = canvas.validate_template(raw, owner_id=_owner_arg(args) or None)
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                st = res.get("stats") or {}
                print(f"模板校验：{'通过' if res.get('ok') else '未通过'}（错误 {st.get('errors', 0)}，提示 {st.get('warnings', 0)}）")
                _print_findings(res.get("findings") or [])
            return 0 if res.get("ok") else 1

        if action == "save":
            raw = json.loads(_read_text(args.file))
            owner = _resolve_owner(getattr(args, "owner", None), default=0)
            t = canvas.save_template(
                raw.get("name") or "",
                raw.get("kind") or "full",
                scope="team" if args.team else "personal",
                owner_id=owner,
                description=raw.get("description") or "",
                graph=raw.get("graph") or {},
                params_schema=raw.get("params_schema") or [],
                ports=raw.get("ports") or {},
                note=args.note or "",
                created_by=owner,
                allow_command=args.allow_command,
            )
            if args.json:
                print(json.dumps({k: v for k, v in t.items() if k != "validation"}, ensure_ascii=False, indent=2))
                return 0
            print(f"已保存模板 {t['id']} v{t['version']} [{t['scope']}/{t['kind']}] {t['name']}")
            warns = [f for f in (t.get("validation") or {}).get("findings", []) if f["level"] == "warn"]
            if warns:
                _print_findings(warns)
            return 0
    except canvas.CanvasError as e:
        print(f"失败: {e}", file=sys.stderr)
        return 1
    except json.JSONDecodeError as e:
        print(f"JSON 解析失败: {e}", file=sys.stderr)
        return 2
    except ValueError as e:
        print(f"失败: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"失败: {e}", file=sys.stderr)
        return 1
    return 2


def _read_json_file(path: str):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as e:
        raise ValueError(f"读取文件失败: {e}")
    except json.JSONDecodeError as e:
        raise ValueError(f"JSON 解析失败: {e}")


def _print_collect_run(run: dict) -> None:
    line = (
        f"运行 {run['id']} | {run.get('engine', '')} | {run['status']} | 抓取 {run['fetched']} 页 | "
        f"记录 {run['records']} | 入库 {run['accepted']} | 重复 {run['duplicates']}"
    )
    print(line)
    if run.get("error"):
        print("错误: " + str(run["error"])[:1000])
    stats = run.get("stats") or {}
    if stats.get("batch_id"):
        print(f"批次: {stats['batch_id']}  订阅投递: {stats.get('deliveries', 0)}")
    if run.get("bridge_task_id") and run["status"] == "waiting_browser":
        print(f"桥接任务: {run['bridge_task_id']}（等待 Chrome/Edge 扩展领取；安装扩展后用令牌轮询）")


def cmd_collect(args) -> int:
    store.init_db()
    sub = args.collect_cmd
    try:
        if sub == "add":
            obj = _read_json_file(args.file)
            if not isinstance(obj, dict):
                raise ValueError("文件须为 JSON 对象")
            spec = obj.get("spec") if "spec" in obj else obj
            name = args.name or obj.get("name") or ""
            engine = args.engine or obj.get("engine") or ""
            owner = _resolve_owner(args.owner, default=0)
            col = collect.save_collector(
                owner, str(name), str(engine), spec, description=str(obj.get("description") or "")
            )
            if args.json:
                print(json.dumps(col, ensure_ascii=False, indent=2))
            else:
                print(
                    f"采集器 {col['id']} v{col['version']}  {col['name']}  engine={col['engine']}  "
                    f"dataset={col['spec']['dataset']}  urls={len(col['spec']['urls'])}"
                )
            return 0
        if sub == "digest":
            d = intel.generate_digest(
                args.date or "", sync=args.sync, triggered_by="cli",
                use_llm=False if args.rule else None,
            )
            if args.json:
                print(json.dumps(d, ensure_ascii=False, indent=2))
            else:
                print(d["markdown"])
            return 0
        if sub == "list":
            cols = collect.list_collectors(_owner_arg(args))
            if args.json:
                print(json.dumps(cols, ensure_ascii=False, indent=2))
                return 0
            if not cols:
                print("暂无采集器")
                return 0
            for c in cols:
                state = "启用" if c["enabled"] else "停用"
                print(f"{c['id']}  {c['engine']:<10}  {c['name']}  dataset={c['spec'].get('dataset', '')}  {state}")
            return 0
        if sub == "show":
            col = collect.get_collector(args.ref, owner_id=_owner_arg(args))
            if not col:
                raise collect.CollectError(f"采集器不存在: {args.ref}")
            print(json.dumps(col, ensure_ascii=False, indent=2))
            return 0
        if sub == "remove":
            if not collect.delete_collector(args.ref, _owner_arg(args)):
                raise collect.CollectError(f"采集器不存在: {args.ref}")
            print("已删除")
            return 0
        if sub in ("enable", "disable"):
            col = collect.set_collector_enabled(args.ref, _owner_arg(args), sub == "enable")
            if not col:
                raise collect.CollectError(f"采集器不存在: {args.ref}")
            print(f"{col['name']} -> {'启用' if col['enabled'] else '停用'}")
            return 0
        if sub == "run":
            run = collect.run_collector(
                args.ref, owner_id=_owner_arg(args), trigger="manual", wait=args.wait, timeout=args.timeout
            )
            if args.json:
                print(json.dumps(run, ensure_ascii=False, indent=2))
            else:
                _print_collect_run(run)
            return 0 if run["status"] != "failed" else 1
        if sub == "runs":
            cid = None
            if args.collector:
                col = collect.get_collector(args.collector, owner_id=_owner_arg(args))
                if not col:
                    raise collect.CollectError(f"采集器不存在: {args.collector}")
                cid = col["id"]
            runs = collect.list_runs(collector_id=cid, owner_id=_owner_arg(args), limit=args.limit)
            if args.json:
                print(json.dumps(runs, ensure_ascii=False, indent=2))
                return 0
            if not runs:
                print("暂无运行记录")
                return 0
            for r in runs:
                print(
                    f"{r['id']}  {r['status']:<15}  {r['engine']:<10}  fetched={r['fetched']} "
                    f"records={r['records']} accepted={r['accepted']}  {r['created_at']}"
                )
            return 0
        if sub == "result":
            run = collect.get_run(args.run_id, owner_id=_owner_arg(args))
            if not run:
                raise collect.CollectError(f"运行不存在: {args.run_id}")
            print(json.dumps(run, ensure_ascii=False, indent=2))
            return 0
        if sub == "tick":
            out = collect.tick(owner_id=_owner_arg(args))
            print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else
                  (f"已执行 {len(out)} 个到期计划" + "".join(
                      f"\n  {o['schedule_id']} -> {o['status']} {o.get('run_id') or ''}" for o in out)))
            return 0
        if sub == "ops":
            steps = _read_json_file(args.steps)
            if isinstance(steps, dict):
                steps = steps.get("steps") or steps.get("actions")
            task = collect.run_browser_ops(
                _resolve_owner(args.owner, default=0), steps, wait=args.wait, timeout=args.timeout
            )
            print(json.dumps(task, ensure_ascii=False, indent=2))
            return 0 if task.get("status") != "failed" else 1
        if sub == "schedule":
            sch_cmd = args.schedule_cmd
            if sch_cmd == "add":
                trig = {}
                if args.every is not None:
                    trig["every"] = args.every
                if args.cron is not None:
                    trig["cron"] = args.cron
                if not trig:
                    raise collect.CollectError("需要 --every 或 --cron")
                sch = collect.save_schedule(
                    _resolve_owner(args.owner, default=0),
                    args.collector,
                    trig,
                    name=args.name or "",
                    enabled=not args.disabled,
                )
                if args.json:
                    print(json.dumps(sch, ensure_ascii=False, indent=2))
                else:
                    nxt = sch.get("next_run_at")
                    print(f"计划 {sch['id']}  {sch['name']}  trigger={sch['trigger']}  "
                          f"{'启用' if sch['enabled'] else '停用'}  next_run_at={nxt}")
                return 0
            if sch_cmd == "list":
                items = collect.list_schedules(_owner_arg(args))
                if args.json:
                    print(json.dumps(items, ensure_ascii=False, indent=2))
                    return 0
                if not items:
                    print("暂无采集计划")
                    return 0
                for s in items:
                    print(f"{s['id']}  {s['name']}  {s.get('collector_name') or s['collector_id']}  "
                          f"trigger={s['trigger']}  {'启用' if s['enabled'] else '停用'}  "
                          f"last={s.get('last_status') or '-'}  next_run_at={s.get('next_run_at')}")
                return 0
            if sch_cmd in ("pause", "resume"):
                sch = collect.set_schedule_enabled(args.ref, _owner_arg(args), sch_cmd == "resume")
                if not sch:
                    raise collect.CollectError(f"计划不存在: {args.ref}")
                print(f"{sch['name']} -> {'启用' if sch['enabled'] else '停用'}")
                return 0
            if sch_cmd == "remove":
                if not collect.delete_schedule(args.ref, _owner_arg(args)):
                    raise collect.CollectError(f"计划不存在: {args.ref}")
                print("已删除")
                return 0
    except (collect.CollectError, ValueError, OSError) as e:
        print(f"失败: {e}", file=sys.stderr)
        return 1
    return 2


def cmd_feed(args) -> int:
    store.init_db()
    sub = args.feed_cmd
    try:
        if sub == "push":
            data = _read_json_file(args.file)
            if isinstance(data, list):
                env = {"schema": feed.FEED_SCHEMA, "dataset": args.dataset or "", "source": args.source or "",
                       "records": data}
            elif isinstance(data, dict):
                env = dict(data)
                if args.dataset:
                    env["dataset"] = args.dataset
                if args.source:
                    env["source"] = args.source
                env.setdefault("schema", feed.FEED_SCHEMA)
            else:
                raise feed.FeedError("文件须为信封对象（含 records）或记录数组")
            report = feed.ingest_envelope(
                env,
                user_id=_resolve_owner(args.owner, default=0),
                dispatch=not args.no_dispatch,
                sync=True,
            )
            if args.json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                print(
                    f"批次 {report['batch_id']} -> dataset={report['dataset']}  收到 {report['received']}  "
                    f"入库 {report['accepted']}  重复 {report['duplicates']}  拒绝 {len(report['rejected'])}  "
                    f"投递 {report['deliveries']}"
                )
                for r in report["rejected"][:10]:
                    print(f"  [拒绝 #{r['index']}] {r['error']}")
            return 0 if report["accepted"] > 0 or not report["rejected"] else 1
        if sub == "pull":
            res = feed.pull_records(dataset=args.dataset, cursor=args.cursor, limit=args.limit)
            text = json.dumps(res, ensure_ascii=False, indent=2)
            if args.out:
                Path(args.out).write_text(text, encoding="utf-8")
                print(f"{args.out}  count={res['count']} cursor={res['cursor']} has_more={res['has_more']}")
            else:
                print(text)
            return 0
        if sub == "datasets":
            items = feed.list_datasets()
            print(json.dumps(items, ensure_ascii=False, indent=2) if args.json else
                  ("\n".join(f"{d['dataset']}  count={d['count']}  last_seq={d['last_seq']}" for d in items) or "暂无数据"))
            return 0
        if sub == "records":
            items = feed.list_records(dataset=args.dataset, limit=args.limit)
            print(json.dumps(items, ensure_ascii=False, indent=2))
            return 0
        if sub == "batches":
            print(json.dumps(feed.list_batches(dataset=args.dataset, limit=args.limit), ensure_ascii=False, indent=2))
            return 0
        if sub == "subscribe":
            sub_rec = feed.add_subscription(
                _resolve_owner(args.owner, default=0),
                args.name,
                args.target_url,
                dataset=args.dataset,
                token=args.token or "",
                enabled=not args.disabled,
            )
            print(json.dumps(sub_rec, ensure_ascii=False, indent=2))
            return 0
        if sub == "subscriptions":
            print(json.dumps(feed.list_subscriptions(_owner_arg(args)), ensure_ascii=False, indent=2))
            return 0
        if sub == "unsubscribe":
            if not feed.delete_subscription(args.ref, _owner_arg(args)):
                raise feed.FeedError(f"订阅不存在: {args.ref}")
            print("已删除")
            return 0
        if sub == "deliveries":
            print(json.dumps(feed.list_deliveries(_owner_arg(args), limit=args.limit), ensure_ascii=False, indent=2))
            return 0
        if sub == "deliver":
            print(json.dumps(feed.deliver_pending(), ensure_ascii=False))
            return 0
    except (feed.FeedError, ValueError, OSError) as e:
        print(f"失败: {e}", file=sys.stderr)
        return 1
    return 2


def cmd_token(args) -> int:
    store.init_db()
    sub = args.token_cmd
    try:
        if sub == "add":
            tok = tokens.add_token(args.name, args.scope, _resolve_owner(args.owner, default=0))
            if args.json:
                print(json.dumps(tok, ensure_ascii=False, indent=2))
            else:
                print(f"令牌 {tok['id']}  {tok['name']}  scopes={','.join(tok['scopes'])}")
                print(f"明文（仅显示一次）: {tok['token']}")
            return 0
        if sub == "digest":
            d = intel.generate_digest(
                args.date or "", sync=args.sync, triggered_by="cli",
                use_llm=False if args.rule else None,
            )
            if args.json:
                print(json.dumps(d, ensure_ascii=False, indent=2))
            else:
                print(d["markdown"])
            return 0
        if sub == "list":
            print(json.dumps(tokens.list_tokens(_owner_arg(args)), ensure_ascii=False, indent=2))
            return 0
        if sub == "revoke":
            ref = args.ref
            if not tokens.revoke_token(ref, _owner_arg(args)):
                raise ValueError(f"令牌不存在: {ref}")
            print("已吊销")
            return 0
    except ValueError as e:
        print(f"失败: {e}", file=sys.stderr)
        return 1
    return 2


def cmd_intel(args) -> int:
    try:
        sub = args.intel_cmd
        if sub == "stats":
            ov = intel.overview()
            if args.json:
                print(json.dumps(ov, ensure_ascii=False, indent=2))
            else:
                st = ov["stats"]
                print(f"AI 情报库: {ov['db']}  总条数={st['total']}  覆盖公司={st['companies']}  近7天={st['week']}  官方来源={st['official']}")
                for c in ov["companies"]:
                    if c["count"]:
                        print(f"  {c['slug']:<14} {c['name_zh']:<18} {c['count']:>4} 条")
            return 0
        if sub == "sync":
            ids = args.source or None
            res = intel.sync_sources(ids, include_disabled=args.all_sources, timeout=args.timeout)
            print(json.dumps({k: res.get(k) for k in ("ok", "sources", "succeeded", "failed", "inserted", "updated", "duplicates")}, ensure_ascii=False))
            for r in res.get("results", []):
                line = f"  {'OK' if r.get('ok') else 'ERR'} {r.get('name')}: 新增 {r.get('inserted', 0)}"
                if r.get("error"):
                    line += f"  ({r['error']})"
                print(line)
            return 0 if res.get("ok") else 1
        if sub == "ingest":
            raw = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
            payload = json.loads(raw)
            rep = intel.ingest_payload(payload, default_company=args.company or "", default_source=args.source or "")
            print(json.dumps({k: rep[k] for k in ("ok", "received", "inserted", "updated", "duplicates", "rejected")}, ensure_ascii=False))
            return 0
        if sub == "digest":
            d = intel.generate_digest(
                args.date or "", sync=args.sync, triggered_by="cli",
                use_llm=False if args.rule else None,
            )
            if args.json:
                print(json.dumps(d, ensure_ascii=False, indent=2))
            else:
                print(d["markdown"])
            return 0
        if sub == "list":
            res = intel.list_items(company=args.company or "", category=args.category or "", q=args.q or "",
                                   page_size=args.limit, sort="latest")
            for it in res["items"]:
                print(f"{it['published_at'][:10]}  [{it['company_slug']}] [{it['category']}] {it['title']}\n    {it['url']}")
            print(f"共 {res['total']} 条")
            return 0
    except (intel.IntelError, ValueError, OSError) as e:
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

    p_cv = sub.add_parser("canvas", help="节点画布：创建、查看、校验、版本与回滚")
    cvsub = p_cv.add_subparsers(dest="canvas_cmd", required=True)
    cn = cvsub.add_parser("new", help="新建画布（空白、--graph 文件或 --template 实例化）")
    cn.add_argument("--title", default="")
    cn.add_argument("--owner", default=None, help="归属用户（用户名或 id），缺省 0")
    cn.add_argument("--contract", default="", help="契约 id（如 video_canvas）")
    cn.add_argument("--graph", default=None, help="图 JSON 文件")
    cn.add_argument("--template", default=None, help="模板 id 或名称")
    cn.add_argument("--param", action="append", default=[], help="模板参数 key=value，可重复")
    cn.add_argument("--note", default="")
    cn.add_argument("--require-valid", action="store_true", help="校验有 error 时拒绝保存")
    cn.add_argument("--json", action="store_true")
    cn.set_defaults(fn=cmd_canvas)

    cl = cvsub.add_parser("list", help="列出画布")
    cl.add_argument("--owner", default=None)
    cl.add_argument("--limit", type=int, default=100)
    cl.add_argument("--json", action="store_true")
    cl.set_defaults(fn=cmd_canvas)

    cs = cvsub.add_parser("show", help="查看画布与校验结果")
    cs.add_argument("canvas_id")
    cs.add_argument("--version", type=int, default=None)
    cs.add_argument("--owner", default=None)
    cs.add_argument("--json", action="store_true")
    cs.set_defaults(fn=cmd_canvas)

    cvv = cvsub.add_parser("validate", help="校验画布或图文件；有 error 时退出码为 1")
    cvv.add_argument("canvas_id", nargs="?", default=None)
    cvv.add_argument("--graph", default=None, help="直接校验图 JSON 文件")
    cvv.add_argument("--version", type=int, default=None)
    cvv.add_argument("--contract", default=None)
    cvv.add_argument("--owner", default=None)
    cvv.add_argument("--json", action="store_true")
    cvv.set_defaults(fn=cmd_canvas)

    cset = cvsub.add_parser("set", help="用图文件替换画布内容，生成新版本")
    cset.add_argument("canvas_id")
    cset.add_argument("--graph", required=True)
    cset.add_argument("--expected-version", type=int, default=None)
    cset.add_argument("--owner", default=None)
    cset.add_argument("--note", default="")
    cset.add_argument("--json", action="store_true")
    cset.set_defaults(fn=cmd_canvas)

    cver = cvsub.add_parser("versions", help="列出版本")
    cver.add_argument("canvas_id")
    cver.add_argument("--owner", default=None)
    cver.add_argument("--json", action="store_true")
    cver.set_defaults(fn=cmd_canvas)

    crb = cvsub.add_parser("rollback", help="回滚到指定版本（生成新版本，不删历史）")
    crb.add_argument("canvas_id")
    crb.add_argument("version", type=int)
    crb.add_argument("--owner", default=None)
    crb.add_argument("--note", default="")
    crb.add_argument("--json", action="store_true")
    crb.set_defaults(fn=cmd_canvas)

    clb = cvsub.add_parser("label", help="给版本命名")
    clb.add_argument("canvas_id")
    clb.add_argument("version", type=int)
    clb.add_argument("label")
    clb.add_argument("--owner", default=None)
    clb.set_defaults(fn=cmd_canvas)

    cdel = cvsub.add_parser("delete", help="删除画布")
    cdel.add_argument("canvas_id")
    cdel.add_argument("--owner", default=None)
    cdel.set_defaults(fn=cmd_canvas)

    cpl = cvsub.add_parser("plan", help="查看脏节点与本次运行计划（不执行）")
    cpl.add_argument("canvas_id")
    cpl.add_argument("--scope", choices=["dirty", "nodes", "all"], default="dirty")
    cpl.add_argument("--node", action="append", default=None, help="scope=nodes 时的节点 id，可重复")
    cpl.add_argument("--owner", default=None)
    cpl.add_argument("--json", action="store_true")
    cpl.set_defaults(fn=cmd_canvas)

    crun = cvsub.add_parser("run", help="执行画布（待重跑节点 / 选定节点 / 全部），同步执行完输出结果")
    crun.add_argument("canvas_id")
    crun.add_argument("--scope", choices=["dirty", "nodes", "all"], default="dirty")
    crun.add_argument("--node", action="append", default=None, help="scope=nodes 时的节点 id，可重复")
    crun.add_argument("--force", action="store_true", help="绕过缓存强制重跑本次范围内的全部节点")
    crun.add_argument("--force-node", action="append", default=None, help="强制重跑指定节点（可重复）")
    crun.add_argument("--workers", type=int, default=None)
    crun.add_argument("--max-calls", type=int, default=None)
    crun.add_argument("--budget-tokens", type=int, default=None)
    crun.add_argument("--version", type=int, default=None)
    crun.add_argument("--owner", default=None)
    crun.add_argument("--json", action="store_true")
    crun.set_defaults(fn=cmd_canvas)

    cap_ = cvsub.add_parser("apply", help="按 ops JSON 文件批量修改图并生成新版本")
    cap_.add_argument("canvas_id")
    cap_.add_argument("--ops", required=True, help="ops JSON 文件（操作列表或 {ops:[...]}）")
    cap_.add_argument("--expected-version", type=int, default=None)
    cap_.add_argument("--owner", default=None)
    cap_.add_argument("--note", default="")
    cap_.add_argument("--json", action="store_true")
    cap_.set_defaults(fn=cmd_canvas)

    cct = cvsub.add_parser("contracts", help="列出可用契约")
    cct.add_argument("--json", action="store_true")
    cct.set_defaults(fn=cmd_canvas)

    p_tpl = sub.add_parser("template", help="模板库：列表、查看、校验、保存")
    tsub = p_tpl.add_subparsers(dest="tpl_cmd", required=True)
    tl = tsub.add_parser("list", help="列出模板（个人、团队、官方）")
    tl.add_argument("--owner", default=None)
    tl.add_argument("--kind", choices=["full", "fragment"], default=None)
    tl.add_argument("--scope", choices=["official", "personal", "team"], default=None)
    tl.add_argument("--json", action="store_true")
    tl.set_defaults(fn=cmd_template)

    ts = tsub.add_parser("show", help="查看模板详情")
    ts.add_argument("ref", help="模板 id 或名称")
    ts.add_argument("--version", type=int, default=None)
    ts.add_argument("--owner", default=None)
    ts.add_argument("--json", action="store_true")
    ts.set_defaults(fn=cmd_template)

    tv = tsub.add_parser("validate", help="校验模板 JSON 文件；有 error 时退出码为 1")
    tv.add_argument("file")
    tv.add_argument("--owner", default=None)
    tv.add_argument("--json", action="store_true")
    tv.set_defaults(fn=cmd_template)

    tsv = tsub.add_parser("save", help="保存模板 JSON 文件为个人或团队模板")
    tsv.add_argument("file")
    tsv.add_argument("--owner", default=None)
    tsv.add_argument("--team", action="store_true", help="保存到团队库（管理员）")
    tsv.add_argument("--note", default="")
    tsv.add_argument("--allow-command", action="store_true", help="允许团队模板包含命令类能力（管理员）")
    tsv.add_argument("--json", action="store_true")
    tsv.set_defaults(fn=cmd_template)

    # ---- 采集（collect）----
    p_col = sub.add_parser("collect", help="网站采集：采集器、立即运行、运行记录、定时计划、扩展桥浏览器操作")
    colsub = p_col.add_subparsers(dest="collect_cmd", required=True)

    co = colsub.add_parser("add", help="从 JSON 文件新建或更新采集器（按名称 upsert）")
    co.add_argument("file", help="采集器 JSON（含 name/engine/spec 或直接是 spec + --name/--engine）")
    co.add_argument("--name", default=None)
    co.add_argument("--engine", choices=list(collect.ENGINES), default=None)
    co.add_argument("--owner", default=None, help="归属用户（用户名或 id），缺省 0")
    co.add_argument("--json", action="store_true")
    co.set_defaults(fn=cmd_collect)

    cl_ = colsub.add_parser("list", help="列出采集器")
    cl_.add_argument("--owner", default=None)
    cl_.add_argument("--json", action="store_true")
    cl_.set_defaults(fn=cmd_collect)

    cs_ = colsub.add_parser("show", help="查看采集器定义")
    cs_.add_argument("ref", help="采集器 id 或名称")
    cs_.add_argument("--owner", default=None)
    cs_.set_defaults(fn=cmd_collect)

    cr_ = colsub.add_parser("remove", help="删除采集器（同时删除其计划）")
    cr_.add_argument("ref")
    cr_.add_argument("--owner", default=None)
    cr_.set_defaults(fn=cmd_collect)

    ce = colsub.add_parser("enable", help="启用采集器")
    ce.add_argument("ref")
    ce.add_argument("--owner", default=None)
    ce.set_defaults(fn=cmd_collect)
    cd = colsub.add_parser("disable", help="停用采集器")
    cd.add_argument("ref")
    cd.add_argument("--owner", default=None)
    cd.set_defaults(fn=cmd_collect)

    crun = colsub.add_parser("run", help="立即运行一次采集")
    crun.add_argument("ref", help="采集器 id 或名称")
    crun.add_argument("--owner", default=None)
    crun.add_argument("--wait", action="store_true", help="extension 引擎：等待浏览器扩展回传（默认立即返回 waiting_browser）")
    crun.add_argument("--timeout", type=float, default=None, help="--wait 的最长等待秒数")
    crun.add_argument("--json", action="store_true")
    crun.set_defaults(fn=cmd_collect)

    cruns = colsub.add_parser("runs", help="列出采集运行记录")
    cruns.add_argument("--collector", default=None)
    cruns.add_argument("--owner", default=None)
    cruns.add_argument("--limit", type=int, default=20)
    cruns.add_argument("--json", action="store_true")
    cruns.set_defaults(fn=cmd_collect)

    cres = colsub.add_parser("result", help="查看单次运行详情（含每页统计与错误）")
    cres.add_argument("run_id")
    cres.add_argument("--owner", default=None)
    cres.set_defaults(fn=cmd_collect)

    ctick = colsub.add_parser("tick", help="立即执行所有到期的启用计划（不等待下个调度周期）")
    ctick.add_argument("--owner", default=None)
    ctick.add_argument("--json", action="store_true")
    ctick.set_defaults(fn=cmd_collect)

    cops = colsub.add_parser("ops", help="通过浏览器扩展执行操作步骤（open/wait/click/fill/press/scroll/extract）")
    cops.add_argument("--steps", required=True, help="步骤 JSON 文件（数组或 {steps:[...]}）")
    cops.add_argument("--owner", default=None)
    cops.add_argument("--wait", action="store_true", help="等待扩展回传结果")
    cops.add_argument("--timeout", type=float, default=30)
    cops.set_defaults(fn=cmd_collect)

    csch = colsub.add_parser("schedule", help="定时计划：新增 / 列表 / 暂停 / 恢复 / 删除")
    schsub = csch.add_subparsers(dest="schedule_cmd", required=True)
    sa = schsub.add_parser("add", help="为采集器添加定时计划")
    sa.add_argument("collector", help="采集器 id 或名称")
    sa.add_argument("--every", default=None, help="间隔：秒数或 30s / 10m / 2h / 1d")
    sa.add_argument("--cron", default=None, help="5 段 cron 表达式：分 时 日 月 周（如 0 */2 * * *）")
    sa.add_argument("--name", default="")
    sa.add_argument("--owner", default=None)
    sa.add_argument("--disabled", action="store_true", help="创建为停用状态")
    sa.add_argument("--json", action="store_true")
    sa.set_defaults(fn=cmd_collect)
    sl = schsub.add_parser("list", help="列出定时计划")
    sl.add_argument("--owner", default=None)
    sl.add_argument("--json", action="store_true")
    sl.set_defaults(fn=cmd_collect)
    for act in ("pause", "resume", "remove"):
        sp = schsub.add_parser(act, help={"pause": "暂停计划", "resume": "恢复计划", "remove": "删除计划"}[act])
        sp.add_argument("ref", help="计划 id 或名称")
        sp.add_argument("--owner", default=None)
        sp.set_defaults(fn=cmd_collect)

    # ---- 数据分发（feed）----
    p_feed = sub.add_parser("feed", help="数据分发：按 omni.feed.v1 信封推送 / 拉取 / 订阅投递")
    feedsub = p_feed.add_subparsers(dest="feed_cmd", required=True)

    fp = feedsub.add_parser("push", help="把信封 JSON 或记录数组推送到数据总线")
    fp.add_argument("file")
    fp.add_argument("--dataset", default=None)
    fp.add_argument("--source", default=None)
    fp.add_argument("--owner", default=None)
    fp.add_argument("--no-dispatch", action="store_true", help="只入库，不触发订阅投递")
    fp.add_argument("--json", action="store_true")
    fp.set_defaults(fn=cmd_feed)

    fpl = feedsub.add_parser("pull", help="按 seq 游标拉取数据（输出 omni.feed.v1 信封）")
    fpl.add_argument("--dataset", default=None)
    fpl.add_argument("--cursor", type=int, default=0)
    fpl.add_argument("--limit", type=int, default=100)
    fpl.add_argument("--out", default=None, help="写入文件而不是打印")
    fpl.set_defaults(fn=cmd_feed)

    fd = feedsub.add_parser("datasets", help="列出数据集")
    fd.add_argument("--json", action="store_true")
    fd.set_defaults(fn=cmd_feed)

    fr = feedsub.add_parser("records", help="查看最新记录")
    fr.add_argument("--dataset", default=None)
    fr.add_argument("--limit", type=int, default=50)
    fr.set_defaults(fn=cmd_feed)

    fb = feedsub.add_parser("batches", help="查看批次记录")
    fb.add_argument("--dataset", default=None)
    fb.add_argument("--limit", type=int, default=50)
    fb.set_defaults(fn=cmd_feed)

    fs = feedsub.add_parser("subscribe", help="登记 webhook 订阅（新数据推送同一信封格式）")
    fs.add_argument("name")
    fs.add_argument("target_url")
    fs.add_argument("--dataset", default="*")
    fs.add_argument("--token", default="", help="目标端 Bearer 令牌（可省）")
    fs.add_argument("--owner", default=None)
    fs.add_argument("--disabled", action="store_true")
    fs.set_defaults(fn=cmd_feed)

    fsl = feedsub.add_parser("subscriptions", help="列出订阅")
    fsl.add_argument("--owner", default=None)
    fsl.set_defaults(fn=cmd_feed)

    fu = feedsub.add_parser("unsubscribe", help="删除订阅")
    fu.add_argument("ref")
    fu.add_argument("--owner", default=None)
    fu.set_defaults(fn=cmd_feed)

    fdl = feedsub.add_parser("deliveries", help="查看投递记录")
    fdl.add_argument("--owner", default=None)
    fdl.add_argument("--limit", type=int, default=50)
    fdl.set_defaults(fn=cmd_feed)

    fdv = feedsub.add_parser("deliver", help="立即重试到期未投递项")
    fdv.set_defaults(fn=cmd_feed)

    # ---- 服务令牌（token）----
    p_tok = sub.add_parser("token", help="服务令牌：集群节点（feed:ingest / feed:pull）与浏览器扩展桥（bridge）")
    toksub = p_tok.add_subparsers(dest="token_cmd", required=True)
    ta = toksub.add_parser("add", help="创建令牌（明文只显示一次）")
    ta.add_argument("name")
    ta.add_argument("--scope", required=True, help="逗号分隔：feed:ingest,feed:pull,bridge")
    ta.add_argument("--owner", default=None)
    ta.add_argument("--json", action="store_true")
    ta.set_defaults(fn=cmd_token)
    tl = toksub.add_parser("list", help="列出令牌（不含明文）")
    tl.add_argument("--owner", default=None)
    tl.set_defaults(fn=cmd_token)
    tr = toksub.add_parser("revoke", help="吊销令牌（id 或名称）")
    tr.add_argument("ref")
    tr.add_argument("--owner", default=None)
    tr.set_defaults(fn=cmd_token)

    # ---- AI 情报库（intel）----
    p_intel = sub.add_parser("intel", help="AI 公司动向与公告库：查看统计 / 手动同步 / 导入记录 / 查询")
    isub = p_intel.add_subparsers(dest="intel_cmd", required=True)
    ist = isub.add_parser("stats", help="情报库概览统计")
    ist.add_argument("--json", action="store_true")
    ist.set_defaults(fn=cmd_intel)
    isy = isub.add_parser("sync", help="手动拉取数据源写入 intel.db（不创建定时任务）")
    isy.add_argument("--source", action="append", help="指定数据源 id 或名称，可重复；缺省拉取全部启用源")
    isy.add_argument("--all-sources", action="store_true", help="包含已停用的数据源")
    isy.add_argument("--timeout", type=float, default=25.0)
    isy.set_defaults(fn=cmd_intel)
    ii = isub.add_parser("ingest", help="从 JSON 文件或标准输入(-)导入记录")
    ii.add_argument("file")
    ii.add_argument("--company", default="")
    ii.add_argument("--source", default="")
    ii.set_defaults(fn=cmd_intel)
    idg = isub.add_parser("digest", help="生成每日 AI 简报（写入门户与 omni 任务列表）")
    idg.add_argument("--date", default="", help="简报日期 YYYY-MM-DD，缺省今天（窗口为最近 24 小时）")
    idg.add_argument("--sync", action="store_true", help="生成前先手动同步启用的数据源")
    idg.add_argument("--rule", action="store_true", help="强制使用内置汇总引擎，不调用大模型")
    idg.add_argument("--json", action="store_true")
    idg.set_defaults(fn=cmd_intel)
    il = isub.add_parser("list", help="列出情报")
    il.add_argument("--company", default="")
    il.add_argument("--category", default="")
    il.add_argument("--q", default="")
    il.add_argument("--limit", type=int, default=20)
    il.set_defaults(fn=cmd_intel)

    args = parser.parse_args(argv)
    return args.fn(args)
