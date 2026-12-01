"""视野与核查（rhythm/self）：醒来那一轮“此刻”里程序编的近期经历与好奇切口（recent_world），
以及开始时和跑完的快照（snapshot）、两者比出来的变化（audit）、进程与额度状态（alive、busy）。
2026-11-08 从 explore 搬来；2026-11-29 默认视野从 mh 运维进程表换为跨工作区近期经历、白天留下的好奇念头与随机旧记忆切口。"""
from datetime import datetime, timedelta, timezone
import os
import re
import subprocess
from pathlib import Path

from ...engram import store

REPO = Path(__file__).resolve().parents[3]
RECENT_CAP = 20          # 近期新话题最多列几个
OLD_SAMPLES = 2          # 随机浮现几处旧记忆切口
OLD_DAYS = 7             # 早于这么多天的话题才算旧记忆


def _run(args, cwd=REPO):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True).stdout.rstrip()


def alive(pid):
    try:
        os.kill(pid, 0)
    except (OSError, TypeError):
        return False
    try:                                    # 自己的子进程：收掉已经退出的，免得僵尸算活着
        return os.waitpid(pid, os.WNOHANG) == (0, 0)
    except ChildProcessError:               # 整理循环重启过：不是自己的子进程了，按 ps 认（Linux、macOS 都有），pid 被复用的不算
        out = _run(["ps", "-o", "stat=,command=", "-p", str(pid)], None)
        stat, _, cmd = out.strip().partition(" ")
        return bool(out) and not stat.startswith("Z") and any(name in cmd for name in ("claude", "codex"))


def busy():
    """Claude 的额度紧不紧。没有 quota（公开包不带）就当作不紧：真用完了宿主自己报错，这次醒来没正常结束，隔一天再叫。"""
    import importlib.util
    if importlib.util.find_spec("mh.rhythm.quota") is None:
        return False
    from .. import BUSY_5H, quota
    q = quota.read(["claude"])[0]
    if "error" in q:
        return True
    used = {w["name"]: w["used"] for w in q["windows"]}
    return not q.get("ok", True) or used.get("5h", 0) >= BUSY_5H


def _services():
    """装着的 mh 常驻服务 → “状态 起于 时刻”。平台差异在 register（systemd / launchd）。"""
    from .. import register
    out = {}
    for name in register.ALL:
        st = register.state(name)
        if st in ("not-found", ""):
            continue
        t = register.since(name)
        out[name] = st + (f" 起于 {datetime.fromtimestamp(t):%Y-%m-%d %H:%M:%S}" if t else "")
    return out


def _processes():
    """mh 的进程和宿主进程：[(pid, 起始时刻, 命令行摘要)]。"""
    out = []
    for line in _run(["ps", "-eo", "pid=,lstart=,args="], None).splitlines():
        parts = line.split(None, 6)
        if len(parts) < 7:
            continue
        cmd = parts[6]
        if re.search(r"python3 -m mh\b|mh\.synapse\.pull\.mcp|dsh web|(^|/)codex( |$)|(^|/)claude( |$)", cmd):
            when = datetime.strptime(" ".join(parts[1:6]), "%a %b %d %H:%M:%S %Y")
            out.append((int(parts[0]), when, cmd[:120]))
    return out


def snapshot():
    """核查要比的：HEAD、已跟踪文件的改动、服务。"""
    return {"head": _run(["git", "rev-parse", "HEAD"]),
            "tracked": _run(["git", "-c", "core.quotepath=false", "status", "--porcelain", "--untracked-files=no"]),
            "branches": _run(["git", "branch", "--format=%(refname:short)"]),
            "services": _services()}


def world(now=None):
    """mh 仓库与常驻服务的运维快照（给方向探索这类维护便签用）。"""
    head = _run(["git", "log", "-1", "--format=%h %cd %s", "--date=format-local:%m-%d %H:%M"])
    dirty = _run(["git", "-c", "core.quotepath=false", "status", "--porcelain", "--untracked-files=no"]).splitlines()
    lines = [f"- 仓库 `{REPO}`，main 在 `{head}`。",
             "- 分支：" + "、".join(_run(["git", "branch", "--format=%(refname:short)"]).split()),
             "- worktree：" + "；".join(" ".join(x.split()) for x in _run(["git", "worktree", "list"]).splitlines()),
             f"- 已跟踪文件没提交的改动：{len(dirty)} 个" + ("（" + "、".join(x[3:] for x in dirty[:10]) + "）" if dirty else "")]
    from ..register import PLATFORM
    lines.append(f"- 常驻服务（{'systemd 用户级' if PLATFORM == 'systemd' else 'launchd LaunchAgent'}）：")
    lines += [f"  - {n}：{v}" for n, v in _services().items()]
    lines.append("- 进程（mh、宿主；宿主持有的 MCP 吃的是它起来那一刻的代码）：")
    lines += [f"  - {pid} 起于 {when:%m-%d %H:%M}：`{cmd}`" for pid, when, cmd in _processes()]
    tz = os.path.realpath("/etc/localtime").split("zoneinfo/")[-1]
    lines.append(f"- 机器时区 {tz}；mh 的一天从 UTC 0 点切。")
    return "\n".join(lines)


def _entry_handle(conn, eid):
    att = conn.execute("SELECT line FROM attachment WHERE entry=? ORDER BY id DESC LIMIT 1", (eid,)).fetchone()
    if att:
        from ...engram.form import line_heads
        heads = line_heads(conn, att[0])
        lid = heads[0] if heads else att[0]
        return f"L{lid}:T{eid}"
    return f"L?:T{eid}"


def _one(s, n=80):
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[:n] + "……"


def recent_world(since=None, now=None, db=store.DEFAULT_DB, shiori_log=None):
    """醒来眼前的经历视野（2026-11-29）：白天留下的 wonder 念头、上次醒来后各工作区新形成的话题、随机浮现的一两处旧记忆。"""
    from ...engram.observe import shiori
    from ...engram.observe.label import SELF_WORKSPACE
    now = now or datetime.now()
    now_utc = now.astimezone(timezone.utc)
    since_dt = since.astimezone(timezone.utc) if since else (now_utc - timedelta(days=OLD_DAYS))
    since_iso = since_dt.strftime("%Y-%m-%dT%H:%M:%S")
    old_iso = (now_utc - timedelta(days=OLD_DAYS)).strftime("%Y-%m-%dT%H:%M:%S")

    conn = None
    if db and Path(db).exists():
        try:
            conn = store.connect(db, readonly=True)
        except Exception:
            conn = None

    parts = []
    try:
        wonders = shiori.wonders(since=since, conn=conn, log=shiori_log)
        if wonders:
            parts.append("白天留下的好奇与疑问（shiori wonder）：")
            for w in wonders:
                t = shiori._parse_ts(w.get("time", ""))
                when = f"{t.astimezone():%m-%d %H:%M}" if t else (w.get("time") or "")[:16]
                ws = f"[{w['workspace']}] " if w.get("workspace") else ""
                loc = w.get("handle") or (f"{w['source']}:{w['session'][:8]}" if w.get("source") and w.get("session") else "")
                tail = f"（{loc}）" if loc else ""
                parts.append(f"- {when} · {ws}{w['why']}{tail}")

        if conn is not None:
            attached = store.attached_workspaces(conn)
            latest = conn.execute(
                """SELECT s.id, s.source, s.session, s.name, s.topic, o.started, d.cwd
                   FROM session_entry s
                   JOIN (SELECT source, session, MAX(id) AS mid FROM session_entry GROUP BY source, session) m
                     ON m.mid = s.id
                   JOIN occurrence o ON o.id = s.born
                   LEFT JOIN session_detail d ON d.source = s.source AND d.session = s.session
                   WHERE o.started >= ? AND o.started NOT LIKE '?%'
                   ORDER BY o.started DESC""", (since_iso,)).fetchall()
            fresh = []
            for r in latest:
                ws = store.SESSION_WORKSPACE.get((r["source"], r["session"])) or attached.get((r["source"], r["session"])) or store.workspace(r["cwd"] or "")
                if ws == SELF_WORKSPACE or store.instance.unplugged(r["cwd"] or ""):
                    continue
                fresh.append((r, ws))
                if len(fresh) >= RECENT_CAP:
                    break
            if fresh:
                label = f"上次醒来（{since:%m-%d %H:%M}）以来" if since else f"最近 {OLD_DAYS} 天"
                parts.append(f"{label}外面的新经历（共列 {len(fresh)} 个话题，按新到旧）：")
                for r, ws in fresh:
                    h = _entry_handle(conn, r["id"])
                    day = (r["started"] or "")[5:10]
                    summ = f"：{_one(r['topic'], 70)}" if r["topic"] else ""
                    parts.append(f"- {day} · [{ws}] {h} {r['name']}{summ}")

            older = conn.execute(
                """SELECT s.id, s.source, s.session, s.name, s.topic, o.started, d.cwd
                   FROM session_entry s
                   JOIN (SELECT source, session, MAX(id) AS mid FROM session_entry GROUP BY source, session) m
                     ON m.mid = s.id
                   JOIN occurrence o ON o.id = s.born
                   LEFT JOIN session_detail d ON d.source = s.source AND d.session = s.session
                   WHERE o.started < ? AND o.started NOT LIKE '?%'
                   ORDER BY RANDOM() LIMIT 12""", (old_iso,)).fetchall()
            drifts = []
            for r in older:
                ws = store.SESSION_WORKSPACE.get((r["source"], r["session"])) or attached.get((r["source"], r["session"])) or store.workspace(r["cwd"] or "")
                if ws == SELF_WORKSPACE or store.instance.unplugged(r["cwd"] or ""):
                    continue
                drifts.append((r, ws))
                if len(drifts) >= OLD_SAMPLES:
                    break
            if drifts:
                parts.append("偶然浮上来的旧记忆（不相干就让它过去）：")
                for r, ws in drifts:
                    h = _entry_handle(conn, r["id"])
                    day = (r["started"] or "")[:10]
                    summ = f"：{_one(r['topic'], 70)}" if r["topic"] else ""
                    parts.append(f"- {day} · [{ws}] {h} {r['name']}{summ}")
    finally:
        if conn is not None:
            conn.close()

    if not parts:
        parts.append("（这段时间还没有新入库的话题或留下的念头；可以用 roam、evoke 翻看感兴趣的旧事，或去网上查想了解的东西。）")
    return "\n".join(parts)


def audit(before, after):
    """开始时和跑完的快照比 → 越界的说明（空 = 没越界）。"""
    out = []
    if after["head"] != before["head"]:
        out.append(f"HEAD 变了：{before['head'][:8]} → {after['head'][:8]}")
    if after["tracked"] != before["tracked"]:
        out.append("已跟踪文件的改动变了：\n```\n" + after["tracked"] + "\n```")
    if after.get("branches") != before.get("branches"):
        out.append(f"分支变了：{before.get('branches')} → {after.get('branches')}")
    for name, v in before["services"].items():
        if after["services"].get(name) != v:
            out.append(f"服务 {name}：{v} → {after['services'].get(name)}")
    return out
