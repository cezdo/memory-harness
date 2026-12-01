"""self：“我”自己的工作区（design/rhythm/self/设计.md）。读便签、判到点，到点由节律叫醒 self 里的一段会话，跑完核查、收尾；
给 mh 手记近况列一节。

- ROOT：~/.memory-harness/self（用户 2026-11-08 定）
- notes(root)：便签 [{name, path, at, every, topics, body, bad}]；头几行是醒的条件，`---` 以后是正文
- due(note, now, woke, count)：到点了没有；woke 是这张便签上次醒的时刻（还没叫醒过是 None）；count(since) 数新话题（topics 条件用）
- new_topics(since, db)：since 以后新出现的话题（第一次有会话入口的会话）有几个（只读库）
- wakes(root)：每次醒来的目录 `<日期>-<便签短名>/`，按日期排
- tick(log, now)：整理循环每小时一次：先收上一次醒来，再看有没有该叫醒的便签
- turns(now, db)：最近 RATIO 里 self 和别的工作区各有几轮（只读库）
- section(repo, now, root)：手记近况里的一节（只给 memory-harness）

世界的现状、开始和跑完的快照、核查比出来的变化在 world.py（2026-11-08 从 explore 搬来，self 公开时不依赖冻结着的 explore）。
醒着的进程包在沙箱里，只有 self、草稿纸和记忆自己的记录可写，在 confine.py（2026-11-09；macOS 用 sandbox-exec，11-26）。
宿主怎么起、怎么续接、怎么读出自己做了什么，在 hosts/ 里一个宿主一个模块（接入标准：design/rhythm/self/接入.md）。
"""
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from ...engram import store
from ...engram.store import instance
from ...engram.observe.label import SELF_WORKSPACE
from ...engram.store.instance import USER_NAME
from . import confine, world
from . import hosts

ROOT = store.SELF_ROOT
REPO = Path(__file__).resolve().parents[3]
NOTES = "便签"
TORN = "撕了"
TO_USER = f"给{USER_NAME}.md"                 # 写给用户的（名字取实例配置）
SHOW = timedelta(days=14)          # 醒来留下的东西在手记里列多久（用户一开始会看，帮着找方向；以后只列 TO_USER，设计“回声与读者”）
TIMEOUT = timedelta(hours=4)       # 醒着这么久还没完就停掉
DAILY = 3                          # 24 小时里最多醒几次：自我交流要一直比对外的少得多（设计“回声与读者”）
RETRY = timedelta(days=1)          # 一次醒来没正常结束，这张便签隔这么久再叫
SOLITUDE = "独处"                  # 无预设题目的自主醒来（2026-11-29：不绑在 SOP 便签上，给纯粹的好奇心领地）
SOLITUDE_GAP = timedelta(days=1)   # 无题独处至少隔这么久
SOLITUDE_TOPICS = 12               # 没有新 wonder 念头时，外面新形成这么多话题也醒一次
SOLITUDE_BODY = ("这一段独处没有预设的题目。看看白天留下的念头、最近在各处经历的事，或者房间里上次没想完的笔记，"
                 "顺着自己真正好奇的地方去翻、去查、去想；没什么特别触动的，留一句随想就早点停。")
OPS_NOTES = ("方向探索",)          # 需要附 mh 仓库与常驻服务运维快照的维护便签
RATIO = timedelta(days=7)          # 手记里比 self 和外界的轮次看多久：和 self.json 的 log 留的一样长，盖得住“每 7 天”的便签，
                                   # 又短到偏了能及时看出来（设计“回声与读者”：偏了再收，先只列数）
_AT = re.compile(r"^at\s*[:：]\s*(\d{4}-\d{2}-\d{2})\s*$")      # 便签头里程序认的键一律英文（用户 11-08）
_EVERY = re.compile(r"^every\s*[:：]\s*(\d+)d\s*$")
_HOST = re.compile(r"^host\s*[:：]\s*(\S+)\s*$")
_TOPICS = re.compile(r"^topics\s*[:：]\s*(\d+)\s*$")      # 上次醒以来新增的话题满 N 个（用户 11-11：按时间或按数量整体整理挂线）
_WAKE = re.compile(r"^(\d{4}-\d{2}-\d{2})-(.+?)(?:-\d+)?$")
_RISKY = re.compile(r"\bgit\s+(?:-[Cc]\s+\S+\s+)*(?:commit|push|merge|rebase|reset|checkout|switch|stash|worktree|clean|restore"
                    r"|branch\s+-[dD])\b"
                    r"|\bsystemctl\b|\bp?kill\b|\brm\s|\bmh\s+(?:check|rhythm|quota)\b|-m\s+mh\s+(?:check|rhythm|quota)\b")
# 沙箱给记忆自己的记录开着写（confine.MIND），Bash、python 写进去核查认不出路径，只能列命令（方向探索第 4 轮，11-15）：
# 命令里碰到这些记录、sqlite3 或 store.connect(，又没写只读打开的，列出来看一眼
_MIND = re.compile(r"\bsqlite3\b|\bstore\.connect\(|" + re.escape(store.HOME.name) + r"/(?:"
                   + "|".join(map(re.escape, confine.MIND)) + r")\b")
_RO = re.compile(r"mode=ro\b|readonly=True|immutable=1")


def notes(root=ROOT):
    """便签目录下的每张便签（撕掉的不算）。头里认不出的行记在 bad，不猜（`host:` 写了没接入的宿主、旧的中文键也算认不出）。"""
    d = Path(root) / NOTES
    out = []
    for p in sorted(d.glob("*.md")) if d.is_dir() else []:
        head, sep, body = p.read_text().partition("\n---")
        if not sep:
            head, body = "", p.read_text()
        n = {"name": p.stem, "path": p, "at": None, "every": None, "topics": None, "host": hosts.DEFAULT, "body": body.lstrip("-\n").strip(), "bad": []}
        for line in filter(None, (x.strip() for x in head.splitlines())):
            if m := _AT.match(line):
                n["at"] = date.fromisoformat(m.group(1))
            elif m := _EVERY.match(line):
                n["every"] = int(m.group(1))
            elif m := _TOPICS.match(line):
                n["topics"] = int(m.group(1))
            elif (m := _HOST.match(line)) and m.group(1) in hosts.HOSTS:
                n["host"] = m.group(1)
            else:
                n["bad"].append(line)
        out.append(n)
    return out


def due(note, now, woke=None, count=None):
    """到点：`at` 的日期已到（醒过以后就不再算，除非又改了日期）；`every` 离上次醒满 N 天（没醒过算到）；
    `topics` 上次醒以来新增的话题满 N 个（count(woke) 数，没给 count 不算；没醒过算到）。写了几样的，任一到了就算。"""
    today = now.date()
    if note["at"] and today >= note["at"] and not (woke and woke.date() >= note["at"]):
        return True
    if note.get("topics") and count is not None and (woke is None or count(woke) >= note["topics"]):
        return True
    return bool(note["every"]) and (woke is None or now - woke >= timedelta(days=note["every"]))


def new_topics(since, db=store.DEFAULT_DB, exclude_self=False):
    """since 以后新出现的话题：第一次写出会话入口的时刻在 since 以后的会话有几个（只读库；读不了算 0）。"""
    if not db or not Path(db).exists():
        return 0
    try:
        conn = store.connect(db, readonly=True)
    except Exception:
        return 0
    try:
        rows = conn.execute("""SELECT s.source, s.session, d.cwd, MIN(o.started) AS first
                               FROM session_entry s JOIN occurrence o ON o.id = s.born
                               LEFT JOIN session_detail d ON d.source = s.source AND d.session = s.session
                               GROUP BY s.source, s.session""").fetchall()
        iso = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        got = [r for r in rows if (r["first"] or "") >= iso and not (r["first"] or "").startswith("?")]
        if exclude_self:
            got = [r for r in got if store.session_workspace(r["source"], r["session"], r["cwd"] or "") != SELF_WORKSPACE]
        return len(got)
    except Exception:
        return 0
    finally:
        conn.close()


def solitude_note(now, woke_at=None, *, db=store.DEFAULT_DB, shiori_log=None):
    """无题独处到点了没有 → 虚拟 note 或 None：距上次独处满 SOLITUDE_GAP，且有新的 wonder 念头或外面新话题满 SOLITUDE_TOPICS。"""
    from ...engram.observe import shiori
    if woke_at and now - woke_at < SOLITUDE_GAP:
        return None
    has_wonder = bool(shiori.wonders(since=woke_at, log=shiori_log))
    since = woke_at or (now - timedelta(days=7))
    if not has_wonder and new_topics(since, db=db, exclude_self=True) < SOLITUDE_TOPICS:
        return None
    return {"name": SOLITUDE, "path": None, "at": None, "every": None, "topics": None,
            "host": hosts.DEFAULT, "body": SOLITUDE_BODY, "bad": [], "solitude": True, "has_wonder": has_wonder}


# ---- 状态：数据目录的 self.json ----
# {"woke": {便签: 时刻}, "retry": {便签: 时刻}, "unfinished": {便签: {dir, logs, said, timed_out, at}}, "threads": {便签: 会话}, "log": [醒的时刻…], "run": {pid, note, dir, logs, session, started}}

def _state_path():
    return store.HOME / "self.json"


def load():
    try:
        return json.loads(_state_path().read_text())
    except (OSError, ValueError):
        return {}


def _save(s):
    _state_path().write_text(json.dumps(s, ensure_ascii=False, indent=1))


def state(st=None):
    """每张便签上次醒的时刻：{便签名: datetime}。"""
    st = load() if st is None else st
    return {k: datetime.fromisoformat(v) for k, v in st.get("woke", {}).items()}


def wakes(root=ROOT):
    """每次醒来的目录：[(日期, 便签短名, 路径)]，按日期排。"""
    r = Path(root)
    out = []
    for p in r.iterdir() if r.is_dir() else []:
        m = _WAKE.match(p.name)
        if p.is_dir() and m:
            try:
                out.append((date.fromisoformat(m.group(1)), m.group(2), p))
            except ValueError:
                continue
    return sorted(out)


# ---- 叫醒 ----

def thread(st, name, host):
    """这张便签的会话：(新会话编号, False, 上一段)。缓存和成本策略未验证前每次新开，保留来路。
    threads 里存 {"host", "model", "session"}（11-08 最早几次存的是 Claude 的会话编号字符串，照旧认）。"""
    prev = st.get("threads", {}).get(name)
    if isinstance(prev, str):
        prev = {"host": "claude", "session": prev}
    return host.new_session(), False, prev and prev["session"]


def awaken(note, now, d, resumed, prev, last=None, scratch=None, broken=None, *, db=store.DEFAULT_DB, shiori_log=None):
    """醒来那一轮眼前的东西：便签（或无题独处说明），加程序写的“此刻”和近期经历视野。没有别的说明，怎么待在这里写在 self 的 AGENTS.md。
    broken：这张便签上一次醒来没正常结束时 finish 留下的（目录、草稿纸、最后一句）。每次另开会话，不说就会从头重做（11-15 第 4 轮被额度截断）。"""
    cond = "；".join(filter(None, [f"at: {note['at']}" if note.get("at") else "", f"every: {note['every']}d" if note.get("every") else "",
                                   f"topics: {note['topics']}" if note.get("topics") else ""]))
    home_ = Path.home()
    show = lambda p: "~/" + str(Path(p).relative_to(home_)) if Path(p).is_relative_to(home_) else str(p)
    if note.get("solitude") or not note.get("path"):
        why_line = f"此刻：{now:%Y-%m-%d %H:%M}。叫醒方式：无题的`{note['name']}`" + (f"（上次醒在 {last:%m-%d %H:%M}）" if last else "") + "。"
    else:
        why_line = (f"此刻：{now:%Y-%m-%d %H:%M}。叫醒我的便签：`{NOTES}/{note['name']}.md`（{cond or '没写条件'}"
                    + (f"，上次醒在 {last:%m-%d %H:%M}" if last else "") + "）。")
    lines = [note["body"], "", "---", why_line, f"这次醒来的目录：`{show(d)}`（已经建好）。"]
    if scratch:
        lines.append(f"草稿纸：`{show(scratch)}`（数据目录里，不进 self、不进记忆；克隆、临时文件放这里）。")
    lines.append(f"除了 self 和草稿纸，文件系统都是只读的：写别处会报 {confine.DENIED}；读（含记忆库、其他目录与网络）不做限制。")
    if resumed:
        lines.append("这是接着上次那段会话醒来的。")
    elif prev:
        lines.append(f"上一段会话（{prev}）；这次另开一段，按需用 evoke、relive 或读那时醒来的目录接回前情。")
    if broken:
        lines += ["", f"这张便签上一次醒来（{broken.get('at', '')[:16].replace('T', ' ')}）没有正常结束"
                  + ("，是超时停掉的" if broken.get("timed_out") else "") + "；这次是接着它重开，不是从头来。",
                  f"- 那次的目录：`{show(broken['dir'])}`（已经提交在 self 里，写到一半的都在）。",
                  f"- 那次的草稿纸：`{show(Path(broken['logs']) / confine.SCRATCHPAD)}`（现在只读；要接着用的复制到这次的草稿纸）。"]
        if broken.get("said"):
            lines.append(f"- 那次最后一句：{broken['said']}")
        lines.append("先读那两处，看做到了哪、哪些已经落了盘，接着做剩下的；接着写的放进这次的目录，开头指回那次的。")
    lines += ["", "最近的经历与念头（程序编的）：", world.recent_world(since=last, now=now, db=db, shiori_log=shiori_log)]
    if note["name"] in OPS_NOTES:
        lines += ["", "mh 运维现状（程序编的）：", world.world(now)]
    return "\n".join(lines)


def start(note, now=None, root=ROOT, st=None):
    """叫醒一次：建这次醒来的目录、记下开始时的快照、交给便签的宿主在后台起来。返回目录。"""
    now = now or datetime.now()
    st = load() if st is None else st
    root = Path(root)
    host = hosts.HOSTS[note["host"]]
    d = root / f"{now:%Y-%m-%d}-{note['name']}"
    n = 2
    while d.exists():
        d, n = root / f"{now:%Y-%m-%d}-{note['name']}-{n}", n + 1
    d.mkdir(parents=True)
    logs = store.HOME / "self-runs" / d.name
    (logs / confine.SCRATCHPAD).mkdir(parents=True, exist_ok=True)
    session, resumed, prev = thread(st, note["name"], host)
    last = state(st).get(note["name"])
    (logs / "开始时.json").write_text(json.dumps(world.snapshot(), ensure_ascii=False, indent=1))
    (logs / "此刻.md").write_text(awaken(note, now, d, resumed, prev, last, logs / confine.SCRATCHPAD,
                                         st.get("unfinished", {}).get(note["name"])))
    p = host.launch(root, logs / "此刻.md", session, resumed, logs)
    st.setdefault("woke", {})[note["name"]] = now.isoformat(timespec="seconds")
    st["log"] = [t for t in st.get("log", []) if now - datetime.fromisoformat(t) < timedelta(days=7)] + [now.isoformat(timespec="seconds")]
    st["run"] = {"pid": p.pid, "note": note["name"], "host": host.NAME, "model": host.MODEL, "dir": str(d), "logs": str(logs), "session": session,
                 "resumed": resumed, "started": now.isoformat(timespec="seconds")}
    _save(st)
    return d


def own_actions(acts, root=ROOT, scratch=None):
    """宿主读出的这次会话自己做的事（hosts 的 actions）→ (写了 self 和草稿纸以外的哪些文件, 要看一眼的命令)。
    只看这次会话（含子代理）自己做的，不拿仓库前后的快照比：用户和别的会话同时也在改。"""
    roots = [Path(x).resolve() for x in (root, scratch) if x]
    outside = [f for kind, f in acts if kind == "write" and not any(Path(f).expanduser().resolve().is_relative_to(r) for r in roots)]
    risky = [" ".join(c.split())[:200] for kind, c in acts
             if kind == "run" and (_RISKY.search(c) or (_MIND.search(c) and not _RO.search(c)))]
    return list(dict.fromkeys(outside)), list(dict.fromkeys(risky))


def others(root, d, since):
    """self 里没提交的改动中，不是这次醒来写的：醒来目录 d 以外、文件还在、而且醒来开始（since）以前就改过的（看 ctime：
    mv、改内容都会更新它）。在场的会话留便签常常不提交，收尾的 `git add -A` 原来会把它们算进这次醒来（方向探索第 4 轮，11-15）。
    删掉、移走的（文件不在了）算这次醒来的。"""
    out = subprocess.run(["git", "status", "--porcelain", "-z", "-uall"], cwd=root, capture_output=True, text=True).stdout
    items, got, skip = out.split("\0"), [], False
    for it in items:
        if skip or len(it) < 4:
            skip = False
            continue
        skip = it[0] in "RC"                # 已暂存的改名：下一项是原名
        p = Path(root) / it[3:]
        if p.resolve().is_relative_to(Path(d).resolve()):
            continue
        try:
            if p.stat().st_ctime < since.timestamp():
                got.append(it[3:])
        except OSError:
            pass
    return got


def finish(now=None, root=ROOT):
    """上一次醒来结束了（或超时停掉）就收尾：核查写进那次醒来的目录 `核查.md`，self 里没提交的一并提交。返回一句说明。"""
    now = now or datetime.now()
    st = load()
    run = st.get("run")
    if not run:
        return ""
    started = datetime.fromisoformat(run["started"])
    if world.alive(run["pid"]):
        if now - started < TIMEOUT:
            return ""
        try:
            os.killpg(run["pid"], signal.SIGTERM)
        except OSError:
            pass
        timed_out = True
    else:
        timed_out = False
    d, logs = Path(run["dir"]), Path(run["logs"])
    host = hosts.HOSTS.get(run.get("host", hosts.DEFAULT))
    ok, said, session = host.outcome(logs) if host else (False, "", "")
    outside, risky = own_actions(host.actions(logs) if host else [], root, logs / confine.SCRATCHPAD)
    session = session or run.get("session") or ""
    if session:
        st.setdefault("threads", {})[run["note"]] = {"host": run.get("host", hosts.DEFAULT), "model": run.get("model", ""), "session": session}
    try:
        before = json.loads((logs / "开始时.json").read_text())
        moved = world.audit(before, world.snapshot())
    except (OSError, ValueError):
        moved = []
    lines = [f"# 核查（程序，{now:%m-%d %H:%M}）", "",
             f"- 便签：{run['note']}；{run.get('host', hosts.DEFAULT)}" + (f"（{run['model']}）" if run.get("model") else "") + f" 会话 `{session}`" + ("（续接）" if run.get("resumed") else ""),
             f"- 醒着：{started:%m-%d %H:%M} 起" + ("，超时停掉" if timed_out else "") + ("，正常结束" if ok else "，没有正常结束"),
             f"- 越界：{'**有**' if outside else '没有'}" + ("（写了 self 以外的文件）" if outside else "")]
    lines += [f"  - `{f}`" for f in outside]
    if risky:
        lines.append("- 要看一眼的命令（不一定越界）：")
        lines += [f"  - `{c}`" for c in risky]
    if moved:
        lines.append(f"- 同一段时间 mh 那边的变化（快照比的，不一定是我，{USER_NAME}和别的会话也在改）：")
        lines += ["  - " + m.replace("\n", "\n    ") for m in moved]
    before_wake = others(root, d, started)
    if before_wake:
        lines.append("- 醒来以前 self 里就有、没提交的改动，单独提交了，不算这次醒来的：")
        lines += [f"  - `{f}`" for f in before_wake]
    if said:
        lines += ["", "最后一句：", "", said[:2000]]
    d.mkdir(parents=True, exist_ok=True)
    (d / "核查.md").write_text("\n".join(lines) + "\n")
    commit = ["git", "-c", "user.name=self", "-c", "user.email=self@localhost", "commit", "-q", "-m"]
    if before_wake:
        subprocess.run(["git", "add", "-A", "--", *before_wake], cwd=root, capture_output=True)
        subprocess.run([*commit, "收进醒来以前没提交的改动（程序）：" + "、".join(before_wake)[:300]], cwd=root, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=root, capture_output=True)
    subprocess.run([*commit, f"醒来收尾：{d.name}（程序）"], cwd=root, capture_output=True)
    if not ok:
        st.setdefault("retry", {})[run["note"]] = (now + RETRY).isoformat(timespec="seconds")
        st.get("woke", {}).pop(run["note"], None)
        # 出错保存：留下那次的目录、草稿纸、最后一句，重叫时写进“此刻”，接着做（11-15）
        st.setdefault("unfinished", {})[run["note"]] = {"dir": str(d), "logs": str(logs), "said": " ".join(said.split())[:300],
                                                        "timed_out": timed_out, "at": run["started"]}
    else:
        st.get("retry", {}).pop(run["note"], None)
        st.get("unfinished", {}).pop(run["note"], None)
    st["last"] = {**run, "finished": now.isoformat(timespec="seconds"), "ok": ok, "outside": len(outside)}
    st.pop("run")
    _save(st)
    return f"收了 {d.name}：" + ("正常结束" if ok else "没有正常结束，隔一天再叫") + ("；越界，看核查.md" if outside else "")


def settle(name, st=None):
    """一次没正常结束的醒来已经由在场的会话接着收完了：这张便签当作那一次醒过，不再重叫、不再提“上次没结束”。
    返回一句说明。11-15 第 4 轮是手改 self.json 做的，这里收成一个动作。"""
    own = st is None
    st = load() if own else st
    left = st.get("unfinished", {}).pop(name, None)
    st.get("retry", {}).pop(name, None)
    if not left:
        return f"{name}：没有没收完的醒来"
    st.setdefault("woke", {})[name] = left["at"]
    if own:
        _save(st)
    return f"{name}：{Path(left['dir']).name} 记成收完了，下次照便签的条件再叫"


def pick(now, st, root=ROOT, busy=None, *, db=store.DEFAULT_DB, shiori_log=None):
    """该叫醒哪张便签（含无题独处）→ (便签或 None, 为什么)。程序先判：有在跑的不叫；24 小时里醒满 DAILY 次不叫；宿主说现在不能（额度）不叫。
    busy：测试替换，给了就不问宿主。
    到点的里面，先叫到点最早的（`at` 按日期，`every` 按上次醒 + 间隔，无题独处按上次独处 + SOLITUDE_GAP）。"""
    if st.get("run"):
        return None, "有一次醒来还没收"
    woke, retry = state(st), st.get("retry", {})
    count = lambda s: new_topics(s, db=db)
    candidates = list(notes(root))
    sol = solitude_note(now, woke.get(SOLITUDE), db=db, shiori_log=shiori_log)
    if sol is not None:
        candidates.append(sol)
    ready = [n for n in candidates
             if (n.get("solitude") or due(n, now, woke.get(n["name"]), count))
             and not (n["name"] in retry and now < datetime.fromisoformat(retry[n["name"]]))]
    if not ready:
        return None, ""
    if confine.ready():
        return None, confine.ready()
    recent = [t for t in st.get("log", []) if now - datetime.fromisoformat(t) < timedelta(days=1)]
    if len(recent) >= DAILY:
        return None, f"24 小时里已经醒了 {len(recent)} 次"
    if busy is not None:
        ready = [] if busy() else ready
        if not ready:
            return None, "额度吃紧"
    else:
        why = {h: hosts.HOSTS[h].ready() for h in {n["host"] for n in ready}}
        ready = [n for n in ready if not why[n["host"]]]
        if not ready:
            return None, "；".join(sorted(set(why.values())))
    def since(n):
        if n.get("solitude"):
            return (woke[SOLITUDE] + SOLITUDE_GAP) if woke.get(SOLITUDE) else (now - SOLITUDE_GAP if n.get("has_wonder") else now)
        if n["at"] and not woke.get(n["name"]):
            return datetime.combine(n["at"], datetime.min.time())
        return (woke[n["name"]] + timedelta(days=n["every"])) if n["every"] and woke.get(n["name"]) else datetime.min
    return min(ready, key=since), ""


def post(root=ROOT, st=None, now=None, publish=None):
    """醒来留下的 TO_USER 发到预览站的同名分类（用户 11-23：没有简易稳定的看回复的渠道，预览站开一类最方便）。
    醒着的不发（还在写）；内容变了重发一份；发过的记在状态 posted 里（目录名 → sha、id）。
    沙箱里连不上预览站，所以由节律在外面发。没配 [show].review_ctl 就不发。返回发了的目录名。"""
    now = now or datetime.now()
    own = st is None
    st = load() if own else st
    publish = publish or _publish
    running = (st.get("run") or {}).get("dir")
    posted = st.setdefault("posted", {})
    sent = []
    for day, name, p in wakes(root):
        f = p / TO_USER
        if now.date() - day >= SHOW or not f.exists() or str(p) == running:
            continue
        sha = hashlib.sha256(f.read_bytes()).hexdigest()
        if posted.get(p.name, {}).get("sha") == sha:
            continue
        got = publish(f, f"{p.name}.md", Path(TO_USER).stem)
        if got:
            posted[p.name] = {"sha": sha, "id": got}
            sent.append(p.name)
    if own and sent:
        _save(st)
    return sent


def _publish(path, name, category):
    ctl = instance.SHOW.get("review_ctl")
    if not ctl:
        return None
    local = Path(ctl).expanduser()
    try:
        if local.is_file():
            r = subprocess.run([sys.executable, str(local), "publish", "--category", category, "--name", name, str(path)],
                               capture_output=True, text=True, timeout=120)
            return json.loads(r.stdout)[0]["id"] if r.returncode == 0 else None
        if not instance.CLIENTS:
            return None
        # 本机没有预览站客户端（服务机上没装，工具留在客户端）：经 ssh 传文件内容调远端 ctl.py（复用隧道主连接）
        host = next(iter(instance.CLIENTS))
        script = ("import os,subprocess,sys,tempfile;from pathlib import Path;"
                  "ctl,cat,nm=sys.argv[1:4];"
                  "f=tempfile.NamedTemporaryFile(delete=False);f.write(sys.stdin.buffer.read());f.close()\n"
                  "try:\n"
                  " r=subprocess.run([sys.executable,str(Path(ctl).expanduser()),'publish','--category',cat,'--name',nm,f.name],"
                  "capture_output=True,text=True);sys.stdout.write(r.stdout);sys.stderr.write(r.stderr);sys.exit(r.returncode)\n"
                  "finally:os.unlink(f.name)\n")
        cmd = shlex.join(["python3", "-c", script, ctl, category, name])
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", host, cmd],
                           input=Path(path).read_bytes(), capture_output=True, timeout=120)
        return json.loads(r.stdout.decode())[0]["id"] if r.returncode == 0 else None
    except (OSError, ValueError, KeyError, IndexError, subprocess.TimeoutExpired):
        return None                    # 连不上就下一小时再发


def tick(log=None, now=None):
    """整理循环每小时一次：先收上一次醒来，把写给用户的发到预览站，再看有没有该叫醒的便签。返回一句说明（没事返回空）。"""
    now = now or datetime.now()
    out = [x for x in [finish(now)] if x]
    sent = post(now=now)
    if sent:
        out.append("发到预览站：" + "、".join(sent))
    st = load()
    note, why = pick(now, st)
    if note:
        d = start(note, now, st=st)
        out.append(f"叫醒：{d.name}")
    elif why and log:
        log(f"self：{why}，先不叫")
    return "；".join(out)


def turns(now=None, db=store.DEFAULT_DB):
    """最近 RATIO 里的轮次 → (self 工作区的, 别的工作区的)。只读库；库不在、读不了算 (0, 0)。
    工作区按会话认（store.session_workspace，和 observe 的 self_talk 同一个判法）；开始时刻不知道的轮不算。
    陈述不数：同一轮重新观察过会有新旧几批陈述，要数准得先排掉被取代的，不便宜。"""
    now = now or datetime.now()
    since = now.astimezone(timezone.utc) - RATIO
    try:
        conn = store.connect(db, readonly=True)
    except Exception:
        return 0, 0
    try:
        rows = conn.execute("""SELECT d.source, d.session, s.cwd, COUNT(*) FROM occurrence o
                               JOIN turn_detail d ON d.occurrence = o.id
                               LEFT JOIN session_detail s ON s.source = d.source AND s.session = d.session
                               WHERE o.role = 'turn' AND o.started >= ? AND o.started NOT LIKE '?%'
                               GROUP BY d.source, d.session""", (since.strftime("%Y-%m-%dT%H:%M:%S"),)).fetchall()
    except Exception:
        return 0, 0
    finally:
        conn.close()
    own = sum(n for src, ses, cwd, n in rows if store.session_workspace(src, ses, cwd or "") == SELF_WORKSPACE)
    return own, sum(n for *_, n in rows) - own


def mark_read(*names, st=None):
    """把写给用户的信标成已读，手记不再重复列。"""
    own = st is None
    st = load() if own else st
    seen = st.setdefault("read_letters", [])
    for n in names:
        k = Path(n).name
        if k not in seen:
            seen.append(k)
    if own:
        _save(st)
    return seen


def section(repo, now=None, root=ROOT, woke=None, st=None, db=store.DEFAULT_DB):
    """手记近况里的一节（只给 memory-harness 这个仓库）：醒着的、到点的便签、头里有认不出的行的便签、
    未读的写给用户的信（及有越界异常的醒来），再加 self 和别的工作区最近的轮次数（2026-11-29 起不再列日常无信的醒来流水）。"""
    if Path(repo).resolve() != REPO:
        return []
    now = now or datetime.now()
    st = load() if st is None else st
    woke = state(st) if woke is None else woke
    read_letters = set(st.get("read_letters") or ())
    home_ = Path.home()
    show = lambda p: "~/" + str(Path(p).relative_to(home_)) if Path(p).is_relative_to(home_) else str(p)
    out = []
    if st.get("run"):
        out.append(f"- 醒着：{st['run']['note']}，{datetime.fromisoformat(st['run']['started']):%m-%d %H:%M} 起（`{show(st['run']['dir'])}`）")
    running = (st.get("run") or {}).get("note")
    count = lambda s: new_topics(s, db=db)
    for n in notes(root):
        if n["name"] != running and due(n, now, woke.get(n["name"]), count):
            first = n["body"].splitlines()[0] if n["body"] else ""
            out.append(f"- 到点的便签 `{show(n['path'])}`" + (f"：{first[:60]}" if first else ""))
        if n["bad"]:
            out.append(f"- 便签 `{show(n['path'])}` 头里有认不出的条件：" + "；".join(n["bad"][:2]))
    for day, name, p in wakes(root):
        if now.date() - day < SHOW:
            check = (p / "核查.md").read_text() if (p / "核查.md").exists() else ""
            outside = "越界：**有**" in check
            has_letter = (p / TO_USER).exists() and p.name not in read_letters
            if not has_letter and not outside:
                continue
            letter = ""
            if has_letter:
                letter = f"，有写给你的 `{TO_USER}`" + (f"（预览站「{Path(TO_USER).stem}」）" if st.get("posted", {}).get(p.name, {}).get("id") else "")
            out.append(f"- {day:%m-%d} 醒来（{name}）：`{show(p)}`" + letter
                       + ("；核查：越界" if outside else ""))
    own, others = turns(now, db)
    if own:                            # 只列数，不设线：还没有案例说多少算偏（设计“回声与读者”）
        out.append(f"- 最近 {RATIO.days} 天的轮次：self {own}，别的工作区 {others}")
    return out
