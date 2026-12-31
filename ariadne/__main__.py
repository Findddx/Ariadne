"""Local owner commands. Never forward chat text into this command line."""

import argparse
from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys
import time

from . import __version__
from .core import Workspace
from .feishu import Feishu, FeishuError
from .hooks import dispatch, reconcile
from .policy import AUTO_ACTIONS


def parser():
    root = argparse.ArgumentParser(prog="python -m ariadne", description="Ariadne 本人工作台")
    root.add_argument("--home", type=Path, default=Path("private/ariadne"), help="本机私密运行目录")
    root.add_argument("--version", action="version", version=__version__)
    commands = root.add_subparsers(dest="cmd", required=True)

    def command(name, help_text, *fields):
        sub = commands.add_parser(name, help=help_text, description=help_text)
        for field in fields:
            sub.add_argument(field)
        return sub

    command("init", "从本人审核过的 JSON 初始化，不联网", "file")
    command("person", "登记或更新一名同事的私密档案", "person", "name").add_argument(
        "--preferences", default="", help="仅记录协作所需偏好，省略会清空旧偏好")
    command("project", "新增项目，默认不授予自动动作", "project", "title").add_argument(
        "--allow", choices=sorted(AUTO_ACTIONS), nargs="+", default=[])
    command("role", "变更同事在项目中的角色，off 撤权", "project", "person").add_argument(
        "role", choices=["member", "oncall", "off"])
    command("open", "新建独立事件，同一编号只开一次", "project", "scope", "title")
    for name, desc in [("pause", "暂停整个项目并撤销待办授权"), ("resume", "恢复项目，不重放旧批准")]:
        command(name, desc, "project")
    counts = command("progress", "登记已核实的进度，自动处理下一步", "scope")
    counts.add_argument("received", type=int)
    counts.add_argument("expected", type=int)
    command("track", "自动观察指定事项的交付文件，不读内容", "scope").add_argument("names", nargs="+")
    command("untrack", "停止跟踪，保留文件", "scope")
    command("accept", "本人确认已检查内容并验收，结束该事项", "scope")
    command("simulate", "本人在本机模拟已验证的同事请求，不可用作收信入口",
            "scope", "event", "actor", "action")
    command("ack", "本人确认已有接手证据", "scope", "person")
    command("resolve", "处理单个待决事项，计算仅演练", "event").add_argument(
        "answer", choices=["approve", "decline", "handled"])
    show = command("show", "查看本地状态、产物和会话编号")
    show.add_argument("scope", nargs="?")
    show.add_argument("--json", action="store_true", help="机器可读的本地报告")
    command("tick", "执行一轮到期复查，离线")
    watch = command("watch", "前台持续复查，按 Ctrl+C 停止")
    watch.add_argument("--seconds", type=int, default=15)
    sync = command("sync", "向飞书提交至多 50 条建群或本人通知")
    check = command("reconcile", "人工核对被阻塞或结果未知的操作，不直接发送")
    check.add_argument("seq", type=int)
    check.add_argument("resolution", choices=["recheck", "absent", "delivered"])
    check.add_argument("--receipt", help="已核对的群 ID 或消息 ID")
    check.add_argument("--sender-stopped", action="store_true", help="确认原发送进程已停止")
    for sub in (watch, sync, check):
        sub.add_argument("--live", action="store_true", required=sub is not watch,
                         help="允许访问真实飞书。sync 或 watch 会建群、向本人发送待发提醒")
    return root


def _display(value):
    print(json.dumps(value, ensure_ascii=False, indent=2), flush=True)


def _report(ws, scope):
    rows = ws.db.execute("""
        SELECT c.id,c.project,c.title,c.phase,c.received,c.expected,c.checked,c.due,c.assigned,
               c.revision,p.enabled,c.chat_id IS NOT NULL AS linked,
               (SELECT substr(request_id,1,8) FROM hooks WHERE scope=c.id AND kind='open'
                AND state!='suppressed' ORDER BY seq LIMIT 1) AS room_tag
        FROM cases c JOIN projects p ON p.id=c.project
        WHERE ? IS NULL OR c.id=? ORDER BY c.id
    """, (scope, scope)).fetchall()
    if not rows:
        raise ValueError("未找到该事项")
    result = []
    for row in rows:
        item = dict(row)
        item["fresh"] = ws._fresh(row)
        watch = ws.db.execute("SELECT state,names,sample FROM watches WHERE scope=?", (row["id"],)).fetchone()
        if watch:
            item["watch"] = watch["state"]
            if scope and watch["state"] == "stable":
                item["missing"] = [k for k, value in json.loads(watch["sample"]).items() if value is None]
        for field in ("checked", "due"):
            if item[field] is not None:
                item[field] = datetime.fromtimestamp(item[field], timezone.utc).isoformat()
        item["pending"] = [dict(r) for r in ws.db.execute("""
            SELECT seq,kind,state,body,receipt FROM hooks WHERE scope=?
            AND state IN ('queued','sending','blocked','uncertain') ORDER BY seq""", (row["id"],))]
        item["decisions"] = [dict(r) for r in ws.db.execute("""
            SELECT event_id,actor,action,reason FROM work WHERE scope=? AND state='waiting'
            ORDER BY rowid""", (row["id"],))]
        if scope:
            item["recent"] = []
            for r in ws.db.execute("""SELECT event_id,revision,actor,action,level,state,artifact,target
                    FROM work WHERE scope=? ORDER BY rowid DESC LIMIT 20""", (scope,)):
                job = dict(r)
                if job["artifact"] is not None:
                    job["artifact"] = json.loads(job["artifact"])
                item["recent"].append(job)
        result.append(item)
    return result


def _summary(rows):
    phases = {"new": "等待核验", "pending": "等待接手", "accepted": "已有接手记录",
              "reviewed": "已复查，尚未解决", "counted": "数量到齐，待本人验收",
              "accepted_by_owner": "本人已验收"}
    states = {"queued": "待发送", "sending": "发送中或中断", "uncertain": "结果未知", "blocked": "核验受阻"}
    for item in rows:
        phase = phases[item["phase"]] if item["enabled"] else "项目已暂停"
        print(f"\n{item['title']}  [{item['project']} / {item['id']}]  {phase}")
        if item["room_tag"]:
            print("  本人会话", item["room_tag"], "已绑定" if item["linked"] else "未绑定")
        if item.get("watch"):
            watch = {"new": "等待首次观察", "checking": "等待稳定", "stable": "两次观测一致",
                     "error": "读取失败，未推断缺件"}
            print("  文件观察", watch[item["watch"]])
        if item["received"] is not None:
            print(f"  最近数量 {item['received']}/{item['expected']}",
                  item["checked"] if item["fresh"] else "依据已失效")
        if item.get("missing"):
            print("  缺少或为空", "、".join(item["missing"]))
        if item["assigned"]:
            print("  拟交给", item["assigned"], "（未自动联系）")
        if item["due"]:
            print("  复查时间", item["due"])
        for job in item["decisions"]:
            print("  待本人处理", job["event_id"], job["reason"])
        for event in item["pending"]:
            print(f"  #{event['seq']}", states[event["state"]],
                  "建立独立会话" if event["kind"] == "open" else event["body"], event["receipt"] or "")
        for job in item.get("recent", []):
            if job["state"] != "generated" or job["revision"] != item["revision"] or not item["fresh"]:
                continue
            data = job["artifact"]
            print("  内部清单 " + "、".join(data) if isinstance(data, list) else "  内部草稿 " + data)


def _transport(ws):
    cfg = ws.config
    if not cfg["app_id"] or not cfg["profile"]:
        raise ValueError("该工作区没有飞书配置，请将演练和真实工作分开")
    return Feishu(cfg["owner"], profile=cfg["profile"], app_id=cfg["app_id"], enabled=True)


def run(ws, a):
    if a.cmd != "init":
        _ = ws.config
    if a.cmd == "init":
        ws.init(json.loads(Path(a.file).read_text(encoding="utf-8-sig")))
    elif a.cmd == "project":
        ws.add_project(a.project, a.title, a.allow)
    elif a.cmd == "person":
        ws.register(a.person, a.name, a.preferences)
    elif a.cmd == "role":
        ws.role(a.project, a.person, a.role)
    elif a.cmd == "open":
        ws.open_case(a.project, a.scope, a.title)
    elif a.cmd in ("pause", "resume"):
        ws.set_enabled(a.project, a.cmd == "resume")
    elif a.cmd == "progress":
        ws.progress(a.scope, a.received, a.expected)
    elif a.cmd == "track":
        print(ws.track(a.scope, a.names))
    elif a.cmd == "untrack":
        ws.untrack(a.scope)
    elif a.cmd == "accept":
        ws.accept(a.scope)
    elif a.cmd == "simulate":
        if ws.config["app_id"]:
            raise ValueError("禁止在真实飞书工作区注入演练请求")
        decision = ws.request(a.scope, a.event, a.actor, a.action, verified=True)
        _display({"mode": "simulation", **asdict(decision)})
    elif a.cmd == "ack":
        ws.acknowledge(a.scope, a.person)
    elif a.cmd == "resolve":
        print(ws.resolve(a.event, a.answer))
    elif a.cmd == "show":
        report = _report(ws, a.scope)
        _display(report) if a.json else _summary(report)
    elif a.cmd == "tick":
        _display({**ws.scan(), "reviewed": ws.tick()})
    elif a.cmd == "sync":
        _display(dispatch(ws.db, _transport(ws)))
    elif a.cmd == "reconcile":
        print(reconcile(ws.db, _transport(ws), a.seq, a.resolution,
                        receipt=a.receipt, sender_stopped=a.sender_stopped))
    elif a.cmd == "watch":
        if not 1 <= a.seconds <= 3600:
            raise ValueError("间隔应在 1 至 3600 秒之间")
        transport = _transport(ws) if a.live else None
        print("已启用飞书发送" if transport else "正在离线复查", flush=True)
        while True:
            result = {**ws.scan(), "reviewed": ws.tick()}
            if transport:
                result.update(dispatch(ws.db, transport))
            if any(result.values()):
                _display(result)
            ws.render()
            time.sleep(a.seconds)
    ws.render()
    if a.cmd in ("init", "progress", "open", "project", "role", "ack", "person", "pause", "resume",
                 "untrack", "accept"):
        print("已在本地记录。可用 show 查看状态，或打开运行目录下的 graph/index.md。")


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        with Workspace(args.home) as ws:
            run(ws, args)
    except KeyboardInterrupt:
        return 130
    except (ValueError, FeishuError, FileExistsError) as exc:
        print(f"未能完成。{exc}", file=sys.stderr)
        return 1
    except (TypeError, sqlite3.Error, OSError):
        print("请检查文件、标识冲突、字段格式、目录权限和数据库状态。已提交的记录可用 show 核对。",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
