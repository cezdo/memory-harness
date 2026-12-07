import argparse
import json
import os
import re
import sys
import unicodedata
from pathlib import Path

if __name__ == "__main__" and sys.argv[1:2] == ["inject"]:
    from .synapse.hosts import forward     # 本机有转发配置就整个转给 mh 服务机，不返回；不接 mh 的目录不转、不出声
    forward.maybe(quiet="")

from . import synapse


def _cols(t):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in t)


class Formatter(argparse.HelpFormatter):
    """按显示宽度折行（中文占两列，argparse 按字数算会超出终端），说明里的“；”另起一行。"""
    TOKEN = re.compile(r"\s+|[^\s\u2e80-\uffef]+[，。；：、）」』〗]*|.[，。；：、）」』〗]*")

    def _split_lines(self, text, width):
        lines = []
        for part in re.split(r"(?<=；)", self._whitespace_matcher.sub(" ", text).strip()):
            line = ""
            for tok in self.TOKEN.findall(part.strip()):
                if line and _cols(line + tok.rstrip()) > width:
                    lines.append(line.rstrip())
                    line = ""
                if line or not tok.isspace():
                    line += tok
            if line.strip():
                lines.append(line.rstrip())
        return lines


class Parser(argparse.ArgumentParser):
    def __init__(self, *a, **k):
        k.setdefault("formatter_class", Formatter)
        super().__init__(*a, **k)


ENGRAM = ["check", "show", "page", "collect", "observe", "form", "request", "requests", "reobserve", "correct", "feedback", "skeleton", "tree", "serve", "listen"]
SYNAPSE = ["inject", "evoke", "relive", "boot", "standing", "roam", "backfill", "mcp"]


def _grouped(argv):
    """engram、synapse 可写可不写（两边的命令不重名）：mh check 即 mh engram check，mh evoke 即 mh synapse evoke。"""
    if argv and argv[0] in ENGRAM:
        return ["engram"] + argv
    if argv and argv[0] in SYNAPSE:
        return ["synapse"] + argv
    return argv


def main():
    if __name__ != "__main__" and sys.argv[1:2] == ["inject"]:   # 装出来的 `mh inject` 不经过模块开头那一下
        from .synapse.hosts import forward
        forward.maybe([sys.executable, "-m", "mh", *sys.argv[1:]], quiet="")
    ap = Parser(prog="mh", description="engram、synapse 可省略：mh check 即 mh engram check，mh evoke 即 mh synapse evoke")
    top = ap.add_subparsers(dest="cmd", required=True)
    eg = top.add_parser("engram", help="写：check 检查不变量与覆盖；"
                                       "show <E|J|C编号…> 沿 Occurrence 回溯；page <来源> <会话前缀> 生成一段会话的阅读页；"
                                       "collect 采集；observe 跑一批观察；form 跑一批形成（--redo 看待重做清单）；常驻循环是 mh rhythm；"
                                       "request <给哪个过程> <被质疑的：E编号 | form_record:编号 | pack:act编号（那次整理的全部陈述）…> "
                                       "--reason … --model …：主会话写一张申请；requests [过程] 列出申请；"
                                       "reobserve --since … --until …（或 --session …） --reason … --model …：写一张再观察的范围申请；"
                                       "reobserve --reread --session … --reason …：补读（当时判了不读、按现在的规则要读的，程序重算、粗读）；"
                                       "correct [--limit N]：按给 observe 的点名申请纠正那几条 E（C1b）；"
                                       "skeleton --workspace … --root … --file … --section … --placements …：按文件申请骨架（--dry-run 预览）；"
                                       "tree [工作区] [--short]：只读导出工作区的挂线树（不给工作区列汇总）；"
                                       "feedback T<入口> --name …|--topic … --reason … --model …：主会话直写的反馈（会话入口）；"
                                       "feedback T<入口>:S<n> --text … --reason … --model …：陈述的反馈（新写一条取代，句柄不变）；"
                                       "serve：远端调用的服务端，代跑只能在这台机器上跑的模型定义（实例配置 [invoke]）；"
                                       "listen：监听 QQ 协议端，事件原样追加进数据目录（实例配置 [listen]）；"
                                       "listen --backfill：补录断线期间缺的消息（默认只统计，--write 才写）")
    eg.add_argument("action", choices=ENGRAM)
    eg.add_argument("--workspace", help="skeleton：骨架所属的工作区")
    eg.add_argument("--root", type=Path, help="skeleton：工作区根目录")
    eg.add_argument("--file", help="skeleton：相对工作区的架构文件")
    eg.add_argument("--section", help="skeleton：包含显式文本树的章节")
    eg.add_argument("--overview", help="skeleton：模块导览表的章节（可选）")
    eg.add_argument("--placements", type=Path, help="skeleton：已有线到节点路径的 JSON 对象")
    eg.add_argument("--short", action="store_true", help="tree：只列日期和名字，不带主题摘要")
    eg.add_argument("--name", help="feedback：改好的名字")
    eg.add_argument("--topic", help="feedback：改好的主题")
    eg.add_argument("--text", help="feedback：改好的陈述正文（句柄写 T…:S…）")
    eg.add_argument("--holder", default="我", help="feedback：谁说的（默认“我”）")
    eg.add_argument("--backfill", action="store_true", help="listen：补录断线期间缺的消息，不常驻")
    eg.add_argument("--write", action="store_true", help="listen --backfill：真的写进文件（默认只统计）")
    eg.add_argument("--days", type=int, default=3, help="listen --backfill：往回看几天（默认 3）")
    eg.add_argument("--count", type=int, default=2000, help="listen --backfill：向协议端要多少条（默认 2000）")
    eg.add_argument("--since", help="reobserve：会话开始时间的下界（ISO，UTC）")
    eg.add_argument("--until", help="reobserve：会话开始时间的上界（不含）")
    eg.add_argument("--dry-run", action="store_true", help="reobserve：只列出会挑中哪些会话，不写申请")
    eg.add_argument("--reread", action="store_true", help="reobserve：补读，不重新预览（2026-10-20）")
    eg.add_argument("--level", help="request（给 form）：问题在哪一级。statement（默认）：陈述的问题，从 pack 起重做、沿用入口和挂线；entry：入口（名字、停在、索引词）的问题，只重新起名、陈述留着、挂线沿用；attach：挂线的问题，只重新挂线；unit：单位的问题（会话被切成两份这类），起名、挂线从头来")
    eg.add_argument("--reason", help="request：理由")
    eg.add_argument("--model", help="request：当时主会话的模型（记进主会话的 Operator）")
    eg.add_argument("--limit", type=int, default=10, help="observe：这一批最多预览几个窗口")
    eg.add_argument("--workers", type=int, default=8, help="observe：并行的模型调用数")
    eg.add_argument("--session", help="observe：只看这个会话（ID 前缀）")
    eg.add_argument("--redo", action="store_true", help="observe、form：只列待重做清单（失败满次数的）")
    eg.add_argument("--brief", action="store_true", help="check：只比对快照、不改写，不列分布（项目现状用）")
    eg.add_argument("args", nargs="*")
    eg.add_argument("--engram-db", type=Path, default=None, help="新库路径（默认数据目录下的 engram.db）")
    eg.add_argument("--focus", help="page：开头回溯哪一条（如 J17398）")
    eg.add_argument("--title", help="page：页面标题（默认用会话标题）")
    eg.add_argument("--note", default="", help="page：导语后面补一句为什么选这一片")
    eg.add_argument("--out", type=Path, help="page：写入文件；默认打印")
    rh = top.add_parser("rhythm", help="节律：常驻的观察循环（采集 → observe 跑一批 → 休眠），memory-harness-observe.service 跑它；"
                                       "--form 是形成循环（form 跑一批 → 休眠），memory-harness-form.service 跑它")
    rh.add_argument("--form", action="store_true", help="跑形成循环，不跑观察循环")
    rh.add_argument("--tidy", action="store_true", help="跑整理循环（维护手记推送的项目现状、检查……），memory-harness-tidy.service 跑它")
    rh.add_argument("--show", action="store_true", help="展示自己的窗口：只读网页“此刻的我”，打开时现编，memory-harness-show.service 跑它")
    rh.add_argument("--tend", action="store_true", help="照看：值班的主体管看板上的警告，memory-harness-tend.service 跑它；--once 只醒一次（强制给主体送心跳）")
    rh.add_argument("--hold", action="store_true", help="看守：按任务负载表 [load] 认进程树、排队、暂停和继续，memory-harness-hold 跑它")
    rh.add_argument("--once", action="store_true", help="只跑一轮就退出")
    rh.add_argument("--round", action="store_true", help="常驻循环起的子进程：不拿锁跑一轮，还忙退出码 3（X9）")
    rh.add_argument("--register", nargs="*", metavar="服务", help="常驻服务按这个平台（systemd / launchd）生成，看和装着的差在哪；"
                                                                  "不点名是三个循环，远端调用的服务端要点名 memory-harness-invoke")
    rh.add_argument("--apply", action="store_true", help="--register：写进去、登记开机自启（不重启正在跑的服务）")
    rh.add_argument("--engram-db", type=Path, default=None, help="新库路径（默认数据目录下的 engram.db）")
    sy = top.add_parser("synapse", help="读：inject、evoke、relive、boot、roam、backfill")
    sub = sy.add_subparsers(dest="cmd", required=True)
    sub.add_parser("inject", help="Claude Code SessionStart hook：从标准输入读宿主 JSON，输出手记推送")
    se = sub.add_parser("evoke", help="按词找记忆（同 MCP 工具 evoke）")
    se.add_argument("words", nargs="*")
    se.add_argument("--grain", default=None, choices=["L", "T", "S"], help=argparse.SUPPRESS)   # 不给主会话看（2026-11-02），照旧能用
    gt = sub.add_parser("relive", help="按句柄读记忆（同 MCP 工具 relive）")
    gt.add_argument("ks", nargs="*", metavar="句柄")
    gt.add_argument("--source", action="store_true", help="来源：陈述依据的 E，J 的旧会话记录和同一段会话现在的话题")
    gt.add_argument("--said", action="store_true", help="陈述给原话预览；E 给原话，长段用返回的续读句柄")
    gt.add_argument("--near", action="store_true", help="陈述：连同所在话题里前后各 3 条")
    gt.add_argument("--recall", nargs="?", const="all", default=None, metavar="N|all",
                    help="历史：all 或数字 N")
    for x in (se, gt):
        x.add_argument("--session", default="", help="当前会话编号（手记推送会写进命令）")
        x.add_argument("--purpose", default="interactive", choices=list(synapse.PURPOSES))
        x.add_argument("--note", default="", help="一句话意见：好用、别扭、找不到……")
    bl = sub.add_parser("boot", aliases=["standing"], help="手记：看某个工作区实际推送的手记（扉页 core.md + 工具 + 近况 + 环境）")
    bl.add_argument("--cwd", default=os.getcwd())
    bl.add_argument("--host", default="claude", help="按哪个宿主看（宿主自己给了的节不给）")
    mp = sub.add_parser("roam", help="走记忆的地图（同 MCP 工具 roam）")
    mp.add_argument("node", nargs="?")
    mp.add_argument("--session", default="")
    mp.add_argument("--purpose", default="interactive", choices=list(synapse.PURPOSES))
    mp.add_argument("--note", default="")
    for x in (gt, mp):
        x.add_argument("--page", type=int, default=None, help="第几页，从 1 起（一页 8 条）")
    sub.add_parser("backfill", help="补足迹：form 内部的拉取（2026-10-20 以前没记的）补成 use，回复里的〖〗认出引用了哪条记忆（调 Jev）；可以重复跑")
    sub.add_parser("mcp", help="常驻的 MCP 服务：各会话的 mh-relay 经数据目录下 run/mcp.sock 连进来，库连接和读视图缓存全机一份（memory-harness-mcp 服务跑它）")
    top.add_parser("reply", help="回复：在实例配置 [reply] 的群里被叫到时回几句（常驻，memory-harness-reply 服务跑它）")
    qa = top.add_parser("quota", help="余力：各家额度（部署自己接，公开包不带）和本机的占用（任务负载表）")
    qa.add_argument("names", nargs="*", help="只看这几家")
    qa.add_argument("--json", action="store_true")
    qa.add_argument("--wait", action="store_true", help="只看一家：用完了就打印要等到的 unix 秒，没用完打印 0，读不到打印 -1")
    top.add_parser("unplug", help="拔掉 mh 起宿主：unplug <claude|codex|dsh|agy> [宿主参数…]，独立 home、不接 mh，测试用（会话不进记忆）")
    top.add_parser("deploy", help="部署：deploy <migrate|install|push> …，数据迁移、安装器、原文推送（design/deploy）")
    if sys.argv[1:2] == ["deploy"]:                           # 后面的参数交给 mh.deploy 自己解析
        from .deploy.__main__ import main as deploy_main
        deploy_main(sys.argv[2:])
        return
    top.add_parser("hosts", help="接宿主：hosts [claude|codex|dsh|agy…] [--apply]，钩子、MCP、开关、内核态、skill 一次装全；不带 --apply 只看")
    if sys.argv[1:2] == ["hosts"]:
        from .synapse.hosts import setup
        sys.exit(setup.main(sys.argv[2:]))
    if sys.argv[1:2] == ["unplug"]:                           # 后面的参数原样交给宿主，不经 argparse
        from .synapse.hosts import unplug
        unplug.main(sys.argv[2:])
        return
    args = ap.parse_args(_grouped(sys.argv[1:]))
    if args.cmd == "engram" and args.action == "serve":       # 常驻，不开库
        from .engram import observe
        from .engram.invoke import serve
        serve.serve(serve.servable(observe.MODELS))
        return
    if args.cmd == "mcp":                                     # 常驻，库在它的工作线程里开
        from .synapse.pull import mcp
        mcp.daemon()
        return
    if args.cmd == "reply":                                   # 常驻，不开库
        from . import reply
        reply.serve()
        return
    if args.cmd == "engram" and args.action == "listen":      # 常驻，不开库
        from .engram.observe import listen
        if args.backfill:
            from .engram.observe import backfill
            backfill.sync(write=args.write, days=args.days, count=args.count)
            return
        listen.serve()
        return
    if args.cmd == "engram":
        from .engram import store as estore
        from .engram import check as echeck, show
        path = args.engram_db or estore.DEFAULT_DB
        conn = estore.connect(path, readonly=args.action == "tree" or (args.action == "skeleton" and args.dry_run))
        if args.action == "check":
            print(echeck.check(conn, path, brief=args.brief))
        elif args.action == "tree":
            from .engram.form import tree as etree
            ws = args.args[0] if args.args else None
            print(etree.render(conn, ws, short=args.short))
        elif args.action == "skeleton":
            from .engram.form import skeleton
            if not all((args.workspace, args.root, args.file, args.section)):
                raise SystemExit("给 --workspace、--root、--file、--section")
            source = skeleton.read_file(args.workspace, args.root, args.file, args.section, args.overview)
            assignments = json.loads(args.placements.read_text()) if args.placements else {}
            print(skeleton.preview(conn, source, assignments))
            if not args.dry_run:
                if not args.model or not args.reason:
                    raise SystemExit("给 --model 和 --reason；预览用 --dry-run")
                with conn:
                    rid = skeleton.request_file(conn, source, assignments, args.reason, estore.main_operator(conn, args.model))
                    act = skeleton.adopt(conn, rid, assignments)
                print(f"骨架申请 {rid} → 采用 {act}：{args.workspace}，{len(source['nodes'])} 个节点、{len(assignments)} 条线")
        elif args.action == "request":
            to, targets = args.args[0], args.args[1:]
            inputs = {}
            for t in targets:
                if t[:1] in estore.HANDLES and t[1:].isdigit():
                    inputs.setdefault(estore.HANDLES[t[0]], []).append(int(t[1:]))
                elif t.startswith("pack:"):
                    inputs.setdefault("form_record", []).extend(r[0] for r in conn.execute(
                        "SELECT id FROM form_record WHERE born=? ORDER BY idx", (int(t[5:]),)))
                elif ":" in t:
                    kind, i = t.split(":", 1)
                    inputs.setdefault(kind, []).append(int(i))
                else:
                    raise SystemExit(f"认不出：{t}")
            if not args.model:
                raise SystemExit("--model：当时主会话的模型")
            if to == "form":                           # 问题在哪一级：点名陈述、E 的默认陈述级，会话切错这类才写 --level unit
                if args.level not in (None, "statement", "entry", "attach", "unit"):
                    raise SystemExit("--level：statement、entry、attach 或 unit")
                inputs["level"] = [args.level or "statement"]
            rid = estore.request(conn, estore.MAIN, to, inputs, args.reason or "", estore.main_operator(conn, args.model), cause="manual")
            conn.commit()
            print(f"申请 {rid}：{estore.MAIN} → {to}，" + "，".join(f"{k} {len(v)} 条" for k, v in inputs.items()))
        elif args.action == "reobserve":
            from .engram import observe as eobserve
            if args.session:
                keys = [tuple(r) for r in conn.execute("SELECT source, session FROM session_detail WHERE session LIKE ?",
                                                       (args.session + "%",))]
            elif args.since and args.until:
                keys = eobserve.reobserve_candidates(conn, args.since, args.until)
            else:
                raise SystemExit("给 --since、--until，或者 --session")
            if args.reread:
                pids = [p for k in keys for p in eobserve.previews_of(conn, *k)]
                if args.dry_run:
                    for p in pids:
                        for g in eobserve.reread_groups(conn, p):
                            print(f"  预览 {p} 第 {g['from']}–{g['to']} 轮，{g['chars']} 字")
                    raise SystemExit(0)
                for p, act, n in eobserve.reread(conn, pids, args.reason or ""):
                    print(f"  预览 {p} → 补读 {act}：{n} 组")
                conn.commit()
                raise SystemExit(0)
            for k in keys:
                print(f"  {k[0]} {k[1]}")
            if args.dry_run or not keys:
                print(f"会挑中 {len(keys)} 段会话（没写申请）")
            else:
                if not args.model:
                    raise SystemExit("--model：当时主会话的模型")
                how = f"--session {args.session}" if args.session else f"--since {args.since} --until {args.until}"
                rid = eobserve.request_reobserve(conn, keys, args.reason or "", estore.main_operator(conn, args.model), how=how)
                conn.commit()
                print(f"再观察的申请 {rid}：{len(keys)} 段会话，排进队列")
        elif args.action == "feedback":
            from .engram import form as eform
            m = re.fullmatch(r"(?:L\d+:)?T(\d+):S(\d+)", args.args[0].strip())
            if m:                                   # 陈述：L3:T5:S2 或 T5:S2，给 --text
                if not args.model or not args.text:
                    raise SystemExit("陈述的反馈要给 --text 和 --model")
                new = eform.feedback_statement(conn, estore.main_operator(conn, args.model), int(m.group(1)), int(m.group(2)),
                                               args.text, args.reason or "", holder=args.holder)
                print(f"反馈：{args.args[0]} → 陈述 {new}（句柄不变）")
            else:
                target = eform.handle_of(args.args[0])
                if not target.startswith("T") or not target[1:].isdigit() or not args.model:
                    raise SystemExit("只接会话入口（T 编号）或陈述（T…:S…），要给 --model")
                new = eform.feedback_entry(conn, estore.main_operator(conn, args.model), int(target[1:]), args.reason or "",
                                           name=args.name, topic=args.topic, holder=args.holder)
                print(f"反馈：{target} → T{new}")
        elif args.action == "requests":
            for to in (args.args or estore.LAYERS):
                for r in estore.requests(conn, to, "all"):
                    print(f"申请 {r['id']}（{r['state']}）{r['from']} → {r['to']}：{r['reason']}  "
                          + "，".join(f"{k} {len(v)} 条" for k, v in r["inputs"].items()) + (f"  认领：{r['acts']}" if r["acts"] else ""))
        elif args.action == "collect":
            from .engram.observe import collect as ecollect
            print(json.dumps(ecollect.run(conn), ensure_ascii=False, indent=1))
        elif args.action == "correct":
            from .engram import observe as eobserve
            done, env = eobserve.correct(conn, limit=args.limit)
            print(f"纠正 {done} 组" + (f"，环境错误 {env} 次" if env else ""))
        elif args.action == "observe":
            from .engram import observe as eobserve
            if args.redo:
                rows = eobserve.redo(conn)
                print(f"待重做 {len(rows)} 件")
                for kind, key, c in rows:
                    what = f"预览（从原文 {key[0]} 开始的窗口）" if kind == "preview" else f"观察（轮次 {list(key[0])}）"
                    print(f"  {what}：" + "、".join(f"{k} ×{n}" for k, n in c.items()))
            else:
                print(eobserve.run(conn, limit=args.limit, workers=args.workers, session=args.session))
        elif args.action == "form":
            from .engram import form as eform
            if args.redo:
                rows = eform.redo(conn)
                print(f"待重做 {len(rows)} 件")
                for step, unit, c in rows:
                    print(f"  {step} {unit[1][:12]}（第一条 E{unit[2]}）：" + "、".join(f"{k} ×{n}" for k, n in c.items()))
            else:
                print(eform.run(conn, limit=args.limit, workers=args.workers, session=args.session))
        elif args.action == "show":
            print("\n\n".join(show.trace(conn, h) for h in args.args))
        else:
            text = show.page(conn, *args.args[:2], focus=args.focus, title=args.title, note=args.note)
            args.out.write_text(text) if args.out else print(text)
    elif args.cmd == "inject":
        from .synapse import push
        print(json.dumps(push.hook(synapse.library(), json.load(sys.stdin)), ensure_ascii=False))
    elif args.cmd in ("evoke", "relive", "roam"):
        from .synapse import pull
        kw = dict(session=args.session, purpose=args.purpose, cwd=os.getcwd(), note=args.note)
        conn = synapse.library()
        if args.cmd == "evoke":
            print(pull.evoke(conn, args.words, grain=args.grain, **kw))
        elif args.cmd == "relive":
            hs, recall = list(args.ks), args.recall
            if recall is not None and recall != "all" and not recall.isdigit():
                hs, recall = [recall] + hs, "all"          # --recall 后面紧跟的是句柄，不是窗口
            print(pull.relive(conn, hs, said=args.said, source=args.source, recall=recall, page=args.page, near=args.near, **kw))
        else:
            print(pull.roam(conn, args.node, page=args.page, **kw))
    elif args.cmd in ("boot", "standing"):
        from .synapse import push
        from .synapse.hosts import forward
        cwd = os.path.abspath(os.path.expanduser(args.cwd))
        # 随参数带上会话原目录；转发后进程的工作目录是服务机的检出。
        forward.maybe([sys.executable, "-m", "mh", "boot", f"--cwd={cwd}", f"--host={args.host}"], cwd=cwd)
        from .engram.store.instance import unplugged
        print("这个目录不接 mh（实例配置 [connect].unplugged），没有手记。" if unplugged(cwd) else push.render(cwd, args.host))
    elif args.cmd == "backfill":
        from .engram import store as estore
        from .synapse import track
        from .synapse.track import cite
        conn = estore.connect(estore.DEFAULT_DB)
        print(f"补成 use：form 内部的拉取 {track.backfill_internal(conn)} 条；引用回填 {'，出错 '.join(map(str, cite.backfill(conn)))} 轮")
    elif args.cmd == "quota":
        try:
            from .rhythm import quota
        except ImportError:                  # 公开包不带 quota（2026-11-08）
            sys.exit("这个安装里没有额度查询（mh/rhythm/quota.py 不随公开包发布）")
        qs = quota.read(args.names or None)
        if args.wait:
            w = quota.wait_until(qs[0])
            print(-1 if w is None else w)
        else:
            print(json.dumps(qs, ensure_ascii=False, indent=1) if args.json else quota.text(qs))
            if not args.json:
                from .rhythm import hold
                print("\n占用：\n" + hold.text())
    elif args.cmd == "rhythm":
        from . import rhythm
        from .rhythm import register
        if args.register is not None:
            names = args.register or list(register.SERVICES)
            if args.apply:
                register.apply(names)
            else:
                print("\n".join(register.diff(n) or f"{register.target(n)}：和生成的一样" for n in names))
            return
        register.stamp()
        log = sys.stderr                    # stamp 换过 stderr，循环的默认参数还是旧的，显式传
        if args.show:
            from .rhythm.show import serve
            serve.serve(log=log)
        elif args.hold:
            from .rhythm import hold
            hold.watch(log=log)
        elif args.tend:
            from .rhythm import tend
            if args.once:
                from .rhythm.show.collect import collect
                print(tend.tick(collect(), force=True) or "没事")
            else:
                tend.serve(log=log)
        elif args.round:
            name = "tidy" if args.tidy else "form" if args.form else "observe"
            sys.exit(rhythm.BUSY_EXIT if rhythm.run_round(name, args.engram_db, log=log) else 0)
        elif args.tidy:
            got = rhythm.tidy_loop(args.engram_db, once=args.once, log=log)
            if args.once:
                print(f"整理：{'、'.join(got or []) or '没有到周期的任务'}")
        elif args.form:
            got = rhythm.form_loop(args.engram_db, once=args.once, log=log)
            if args.once and got:
                print(f"形成 处理 {got[0]}，环境错误 {got[1]}")
        else:
            got = rhythm.observe_loop(args.engram_db, once=args.once, log=log)
            if args.once and got:
                print(f"新轮次 {got[0]}，处理 {got[1]}，环境错误 {got[2]}")


if __name__ == "__main__":     # 装出来的 `mh` 先 import 本模块再调 main()：不加这句每条命令跑两遍
    main()
