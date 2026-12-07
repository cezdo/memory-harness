"""手记推送的“项目现状”（design/synapse/设计.md，2026-10-20）：新会话一开头要 ls、git log、看服务、跑检查才摸得清项目，
这些由程序事先编好。手写的部分在 design/synapse/workspace-status/<工作区>.md（仓库、服务、检查命令、目录说明），其余从 git、
服务（rhythm.register：systemd 或 launchd）和检查命令读。整理循环（rhythm --tidy）定时调 write 编好、调 run_check 跑检查，都存进数据目录；手记推送只读编好的（read），
按宿主去掉它自己给了的节，读不到就不给这一节。纯程序。"""
import re
import shlex
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from ...engram.store.instance import resource

SOURCES = resource("workspace_status", Path(__file__).resolve().parents[3] / "design/synapse/workspace-status", "workspace-status")
ACTIVE_DAYS = 3          # 近几天有提交算活跃
COMMITS = 6              # 最近的提交列几条
DIRTY = 6                # 没提交的改动列几个文件
CUT = 72                 # 一行最多几个字
ERR_HOURS = 6            # 服务看近几个小时的出错
ERR = re.compile(r"：(env_error|timeout|content_error)：|出错：|Traceback")   # act 失败（observe、form 的日志行）、循环出错
CHECK_TIMEOUT = 300      # 检查命令最多跑几秒
KERNEL_DAYS = 3          # 内核日志看近几天的 warn：窗口外改了内核（engram.elevate.view，2026-10-30；天数和 ACTIVE_DAYS 一样）
# 宿主自己在会话接入时给了的，不再给（2026-10-20）：Claude Code 自带 git 状态和最近 5 次提交
HOST_GIVES = {"claude": ("最近的提交", "没提交的改动")}


def _out():
    from ...engram import store
    return store.HOME / "status"


def _run(args, cwd=None):
    try:
        return subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=20).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _cut(s, n=CUT):
    s = " ".join(s.split())
    return s if len(s) <= n else s[:n - 1] + "…"


def source(ws):
    """读近况手写配置（含 runbook 路径和自动更新开关）；没有该工作区的文件就返回 None。"""
    f = SOURCES / f"{ws}.md"
    if not f.exists():
        return None
    text = f.read_text()
    cfg = {"repo": None, "services": [], "check": None, "runbook": None, "runbook_auto": False,
           "notes": {}, "reflex": []}
    if "## 反射" in text:                      # 反射条目：推送时放近况最前，这里先摘出来，别混进目录说明
        head, _, rest = text.partition("## 反射")
        block, mark, tail = rest.partition("\n## ")
        cfg["reflex"] = [l for l in block.splitlines() if l.strip().startswith("- ")]
        text = head + ("## " + tail if mark else "")
    for line in text.splitlines():
        m = re.match(r"- (仓库|服务|检查|runbook|runbook 自动更新)：(.+)", line)
        if m and "## 目录" not in text.split(line)[0]:
            k, v = m.groups()
            if k == "仓库":
                cfg["repo"] = Path(v.strip()).expanduser()
            elif k == "检查":
                cfg["check"] = v.strip()
            elif k == "runbook":
                cfg["runbook"] = v.strip()
            elif k == "runbook 自动更新":
                cfg["runbook_auto"] = v.strip() == "开"
            else:
                cfg["services"] = [x.strip() for x in re.split(r"[、,，]", v) if x.strip()]
    body = text.split("## 目录", 1)[1] if "## 目录" in text else ""
    for m in re.finditer(r"^- (\S+?)：(.+)$", body, re.M):
        cfg["notes"][m.group(1)] = m.group(2).strip()
    return cfg


def _dirs(repo, notes):
    """目录压成一行（2026-10-24：说明和 AGENTS.md 重复，只留活跃度）：近几天有提交的、不进 git 的、很久没动的。"""
    since = (datetime.now() - timedelta(days=ACTIVE_DAYS)).strftime("%Y-%m-%d")
    names = sorted(p.name + ("/" if p.is_dir() else "") for p in repo.iterdir() if not p.name.startswith("."))
    names = [n for n in names if n in notes or n.rstrip("/") in {x.rstrip("/") for x in notes}] + \
            [n for n in names if n not in notes and n.endswith("/")]
    active, ignored, still = [], [], []
    for n in dict.fromkeys(names):
        if subprocess.run(["git", "check-ignore", "-q", n], cwd=repo).returncode == 0:
            ignored.append(n)
            continue
        k = len(_run(["git", "log", f"--since={since}", "--format=%h", "--", n], repo).splitlines())
        if k:
            active.append(f"{n}（{k}）")
        else:
            last = _run(["git", "log", "-1", "--format=%cs", "--", n], repo)
            still.append(f"{n}（{last[5:]} 起）" if last else n)
    bits = [f"近 {ACTIVE_DAYS} 天有提交：" + "、".join(active)] if active else []
    bits += ["不进 git：" + "、".join(ignored)] if ignored else []
    bits += ["没动：" + "、".join(still)] if still else []
    return ["- " + "；".join(bits)] if bits else []


def _worktrees(repo):
    repo = Path(repo).resolve()
    out, cur = [], {}
    for line in _run(["git", "worktree", "list", "--porcelain"], repo).splitlines() + [""]:
        if not line:
            if cur.get("worktree") and Path(cur["worktree"]).resolve() != repo:
                name = cur["worktree"].replace(str(Path.home()), "~")
                if not Path(cur["worktree"]).is_dir():          # 目录删了但还没 git worktree prune：别再当活的工作树
                    out.append(f"{name}（目录已不在，`git worktree prune` 清掉）")
                else:
                    br = cur.get("branch", "").removeprefix("refs/heads/") or "（游离）"
                    if br != "（游离）" and subprocess.run(["git", "merge-base", "--is-ancestor", br, "HEAD"], cwd=repo).returncode == 0:
                        state = "已合进当前分支，可以删"
                    else:
                        ahead = _run(["git", "rev-list", "--count", f"HEAD..{br}"], repo) if br != "（游离）" else "?"
                        state = f"没合，领先 {ahead} 个提交"
                    out.append(f"{name}（{br}，{state}）")
            cur = {}
            continue
        k, _, v = line.partition(" ")
        cur[k] = v
    return out


# 常驻进程实际一直用着的代码（2026-11-26）：三个循环每一轮在子进程里跑、载入当时的代码，常驻的只是锁、叫醒、休眠那一层；
# 没列的服务按整个 mh/ 算
RESIDENT = {f"memory-harness-{n}": ("mh/rhythm/__init__.py", "mh/__main__.py", "mh/engram/store") for n in ("observe", "form", "tidy")}


def _services(names, repo=None):
    """都在跑、近几个小时没出错就压成一行；有异常的才单列（2026-10-24：只推异常）。
    常驻进程不重新加载代码：起来以后它用着的代码（RESIDENT，没列的按 mh/ 整个目录）又有提交的列一行
    （哪个进程跑哪一版代码原来没有东西报，方向探索第 3、4 轮各撞上一次）。"""
    from ...rhythm import register
    ok, bad, behind = [], [], []
    lasts = {}

    def last(paths):
        if paths not in lasts:
            lasts[paths] = _run(["git", "log", "-1", "--format=%ct %h %cd", "--date=format-local:%m-%d %H:%M", "--", *paths],
                                repo).split(None, 2) if repo else []
        return lasts[paths]
    newest = None
    for s in names:
        st = register.state(s)
        if not st:
            continue
        lt = last(RESIDENT.get(s, ("mh",)))
        up = register.since(s) if st == "active" and len(lt) == 3 else None
        if up and up < int(lt[0]):
            behind.append(s.removeprefix("memory-harness-"))
            newest = max(newest or lt, lt, key=lambda x: int(x[0]))
        errs = [x for x in register.lines(s, ERR_HOURS) if ERR.search(x[1])]
        short = s.removeprefix("memory-harness-")
        if st == "active" and not errs:
            ok.append(short)
        else:
            bad.append(f"- {s}：{'在跑' if st == 'active' else st}" + (_errors(errs) if errs else ""))
    head = [f"- {'、'.join(ok)} {'都' if len(ok) > 1 else ''}在跑，近 {ERR_HOURS} 小时没有出错"] if ok else []
    late = [f"- {'、'.join(behind)} 起来以后它常驻用着的代码又有提交（最新 {newest[1]}，{newest[2]}）：挑空档重启"] if behind else []
    return head + late + bad


REMOTE_TIMEOUT = 30


def services(names, repo=None, clients=None, ssh=None):
    """服务一节（2026-11-26：服务机和客户端分开以后，listen、reply、show、tend 留在客户端，本机看是 not-found）：
    本机装着的照 _services；本机没装的经 ssh 去 [deploy.clients] 各台看，那台装着的那几行前面标上机器名；哪台都没装的照旧报 not-found。
    取不回来的标一行，不静默。"""
    from ...rhythm import register
    from ...engram.store.instance import CLIENTS
    clients = CLIENTS if clients is None else clients
    here = [s for s in names if register.state(s) != "not-found"]
    out, missing = _services(here, repo), [s for s in names if s not in here]
    for host in clients:
        if not missing:
            break
        try:
            got = (ssh or _ssh_services)(host, missing)
        except Exception as e:
            out.append(f"- {host} 上的服务看不到：{_cut(str(e), 60)}")
            continue
        out += [f"- {host}：" + x.removeprefix("- ") for x in got["lines"]]
        missing = [s for s in missing if s not in got["found"]]
    return out + [f"- {s}：not-found" for s in missing]


def _ssh_services(host, names):
    """到客户端跑本模块的 services 命令 → {"found": 那台装着的, "lines": 那台编好的几行}。"""
    import json
    cmd = f"cd memory-harness && MH_NO_FORWARD=1 python3 -m mh.synapse.push.status services {' '.join(names)}"
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, cmd],
                       capture_output=True, text=True, timeout=REMOTE_TIMEOUT)
    if r.returncode:
        raise RuntimeError((r.stderr.strip().splitlines() or [f"退出码 {r.returncode}"])[-1])
    return json.loads(r.stdout)


def _local_services(names):
    """本机装着的那几个，编好服务行（客户端被服务机经 ssh 问时跑）。"""
    from ...rhythm import register
    found = [s for s in names if register.state(s) not in ("", "not-found")]
    return {"found": found, "lines": _services(found, Path.home() / "memory-harness")}


def _errors(lines):
    """[(ISO 时刻, 正文)] 里挑出的出错行 → “；近 6 小时出错 N 行，最后一次 HH:MM：……”；没有就说没有。"""
    if not lines:
        return f"；近 {ERR_HOURS} 小时没有出错"
    at, msg = lines[-1]
    return f"；近 {ERR_HOURS} 小时出错 {len(lines)} 行，最后一次 {at[11:16]}：{_cut(msg, 60)}"


def compile(ws, home=None):
    """编一个工作区的项目现状 → 文本；这个工作区没有手写的部分、或者仓库不在了，返回 None。"""
    cfg = source(ws)
    if not cfg or not cfg["repo"] or not (cfg["repo"] / ".git").exists():
        return None
    repo = cfg["repo"]
    parts = []
    from .. import reflex
    ref = reflex.section(cfg["reflex"])
    if ref:                          # 稳定的在前：反射比近况的其余节都稳（环境级 + 本工作区）
        parts += [*ref, ""]
    marks = _shiori(ws)
    if marks:
        parts += [SHIORI_HEAD, *marks, ""]
    parts += ["### 目录", *_dirs(repo, cfg["notes"])]
    wts = _worktrees(repo)
    if wts:
        parts.append("- 别处的 worktree：" + "；".join(wts))
    log = _run(["git", "log", f"-{COMMITS}", "--format=%h %cd %s", "--date=format-local:%m-%d %H:%M"], repo).splitlines()
    if log:
        parts += ["", "### 最近的提交", *[f"- {_cut(x)}" for x in log]]
    dirty = [x.split(None, 1)[1].split(" -> ")[-1] for x in _run(["git", "-c", "core.quotepath=false", "status", "--porcelain"], repo).splitlines() if x.strip()]
    parts += ["", "### 没提交的改动"] + ([f"- {len(dirty)} 个文件（可能是别的会话做到一半）：" + "、".join(dirty[:DIRTY])
                                         + ("……" if len(dirty) > DIRTY else "")] + _dirty_sources(repo, dirty[:DIRTY * 3], ws) if dirty else ["- 没有"])
    svc = services(cfg["services"], repo)
    if svc:
        parts += ["", "### 服务", *svc]
    kernel = _kernel(repo)
    if kernel:
        parts += ["", "### 内核日志（warn，`python3 -m mh.engram.elevate log` 看全部，给编号展开）", *kernel]
    check = _read_stamped((home or _out()) / f"{ws}.check") if cfg["check"] else None
    if check:
        at, body = check
        prev = _read_stamped((home or _out()) / f"{ws}.check.prev")
        parts += ["", f"### 检查（`{cfg['check']}`，{at:%m-%d %H:%M} 跑）", *changed(body, prev)]
    if cfg["runbook"]:
        from . import runbook
        rb = runbook.section(ws, repo, cfg["runbook"], home)
        if rb:
            parts += ["", f"### runbook（`{cfg['runbook']}`）", *rb]
    try:
        from ...rhythm import self as own   # self 工作区（2026-11-08）：到点的便签、醒来留下的东西
        sf = own.section(repo)
    except Exception:
        sf = []
    if sf:
        parts += ["", "### self（我自己的工作区）", *sf]
    near = _recent(ws)                 # 放最后：送手记时 recent.drop_self 只切这一节
    if near:
        parts += ["", near]
    return "\n".join(parts)


def _kernel(repo, log=None, now=None):
    """内核（core.md）在这个仓库里时，近 KERNEL_DAYS 天的 warn 行；没有就是空，不出声（像只看 dmesg -l warn）。"""
    from . import CORE
    from ...engram.elevate import view
    from ...engram.store import HOME
    try:
        Path(CORE).resolve().relative_to(Path(repo).resolve())
    except ValueError:
        return []
    since = (now or datetime.now(timezone.utc)) - timedelta(days=KERNEL_DAYS)
    return [f"- {x}" for x in view(log or HOME / "kernel-log.jsonl", "warn", since)]


def _dirty_sources(repo, files, ws):
    """没提交的改动是哪段会话碰的（recent.dirty_sources）；读库出任何错都不给。"""
    try:
        from .. import library
        from . import recent
        conn = library()
        try:
            return ["  " + x for x in recent.dirty_sources(conn, repo, files, ws)]
        finally:
            conn.close()
    except Exception:
        return []


SHIORI_HEAD = "### 手边备忘（近 7 天夹的栞）"


def _shiori(ws, conn=None):
    """手边备忘（shiori，2026-11-29 改为近 7 天 RAM 级工作集）：当前工作区近 7 天夹的 important 栞，已形成话题的带 L:T 句柄。"""
    try:
        from .. import library
        from ...engram.observe import shiori
        from .recent import HOST, short
        own = conn is None
        conn = conn or library()
        try:
            rows = shiori.recent(conn, ws)
        finally:
            if own and conn is not None:
                conn.close()
    except Exception:
        return []
    out = []
    for r in rows:
        t = shiori._parse_ts(r.get("time", ""))
        when = f"{t.astimezone():%m-%d %H:%M}" if t else (r.get("time") or "")[5:16].replace("T", " ")
        why = _cut(r["why"], 100)
        if r.get("handle"):
            out.append(f"- {when} · {why}（{r['handle']}）")
        else:
            src, ses = r.get("source") or "", r.get("session") or ""
            where = HOST.get(src, src) + (f"（{short(ses)}）" if ses else "")
            out.append(f"- {when} · {where} · {why}" if where else f"- {when} · {why}")
    return out


def _recent(ws):
    """最近停下的几件事（recent.py）；读库出任何错都不给这一节，不影响项目现状。"""
    try:
        from .. import library
        from . import recent
        conn = library()
        try:
            return recent.compile(conn, ws)
        finally:
            conn.close()
    except Exception:
        return None


def run_check(ws, home=None, *, failures=None):
    """跑手写部分里写的检查命令，结果存进数据目录 status/<工作区>.check（第一行是跑的时刻）；没写命令返回 False。"""
    cfg = source(ws)
    if not cfg or not cfg["check"] or not cfg["repo"]:
        return False
    command = cfg["check"]
    if command.startswith("python3 -m mh "):
        command = shlex.quote(sys.executable) + command[len("python3"):]
    try:
        r = subprocess.run(command, shell=True, cwd=cfg["repo"], capture_output=True, text=True, timeout=CHECK_TIMEOUT)
        text = r.stdout.strip()
        if r.returncode:
            last = (r.stderr.strip().splitlines() or text.splitlines() or ["没有诊断输出"])[-1]
            text = f"检查失败（退出码 {r.returncode}）：{_cut(last, 240)}" + ("\n" + text if text else "")
        elif not text:
            text = "检查成功，无输出"
    except subprocess.TimeoutExpired:
        text = f"检查失败：超过 {CHECK_TIMEOUT} 秒没跑完"
    except OSError as exc:
        text = f"检查失败：{exc}"
    d = home or _out()
    d.mkdir(parents=True, exist_ok=True)
    if (d / f"{ws}.check").exists():                    # 上一次的留一份，编现状时只推变了的
        (d / f"{ws}.check").replace(d / f"{ws}.check.prev")
    (d / f"{ws}.check").write_text(f"<!-- 编于 {datetime.now(timezone.utc).isoformat(timespec='seconds')} -->\n{text}\n")
    if failures is not None and (problem := check_problem(text)):
        failures.append(f"{ws}：{problem}")
    return True


VOLATILE = ("observe：待观测",)       # 每次都在变、不算异常的项


def _key(line):
    """一行检查结果的键：数字前面那部分（“- 记下的引用未命中（event，条数）”）。"""
    return re.split(r"：\s*\d", line, 1)[0]


def check_problem(body):
    """检查失败的第一行；也认旧缓存里没有输出或超时的写法。"""
    first = body.partition("\n")[0]
    old_exit = re.match(r"（没有输出，退出码 (-?\d+)：", first)
    if first.startswith(("检查失败", "（超过 ")) or (old_exit and int(old_exit[1]) != 0):
        return first
    return ""


def changed(body, prev):
    """检查结果只推和上一次相比变了的项（2026-10-24）：新出现的、数字变了的；第一行的总数和 VOLATILE 不算。
    没有上一次就全推；都没变就一行。"""
    problem = check_problem(body)
    if problem:
        return ["- " + problem]
    if prev and check_problem(prev[1]):
        return ["- 检查已恢复", *body.splitlines()]
    lines = [x for x in body.splitlines() if x.strip().startswith("- ")]
    if not prev:
        return [x for x in body.splitlines() if x.strip()]
    at, old = prev
    before = {_key(x): x for x in old.splitlines() if x.strip().startswith("- ")}
    was = lambda k: before[k][len(k):].lstrip("：").strip()[:30]
    diff = [x + (f"（上次：{was(_key(x))}）" if _key(x) in before else "（新出现）")
            for x in lines if before.get(_key(x)) != x and not any(v in x for v in VOLATILE)]
    current = {_key(x) for x in lines}
    sparse = body.startswith("检查了 ") and old.startswith("检查了 ")   # mh check 省略零项；自定义命令不推断数字
    for key, line in before.items():
        if key not in current and not any(v in line for v in VOLATILE):
            count = re.match(r"：\s*(\d+)", line[len(key):])
            if count and int(count[1]):
                value = "0" if sparse else "本次未列出"
                diff.append(f"{key}：{value}（上次：{count[1]}）")
    return diff or [f"- 和上一次（{at:%m-%d %H:%M}）比没有变化"]


def _read_stamped(f):
    """数据目录里编好的文件 → (编好的时刻, 正文)；没有就 None。"""
    try:
        lines = f.read_text().splitlines()
    except OSError:
        return None
    m = re.match(r"<!-- 编于 (\S+) -->", lines[0]) if lines else None
    at = datetime.fromisoformat(m.group(1)).astimezone() if m else None
    return at, "\n".join(lines[1:] if m else lines).strip()


def write(ws, home=None):
    """编好存进数据目录 status/<工作区>.md（第一行是编好的时刻）。返回写了没有。"""
    text = compile(ws, home)
    if text is None:
        return False
    d = home or _out()
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{ws}.md").write_text(f"<!-- 编于 {datetime.now(timezone.utc).isoformat(timespec='seconds')} -->\n{text}\n")
    return True


def _given(part, drop):
    """宿主自己给了的节去掉；宿主给不了的行（没提交的改动是谁碰的）留下，没有就整节去掉。"""
    if not any(part.startswith(f"### {h}") for h in drop):
        return part
    from .recent import TOUCHED
    keep = [l for l in part.splitlines()[1:] if TOUCHED in l and l.startswith("  - ")]
    return "\n".join([part.splitlines()[0], *(l[2:] for l in keep)]) if keep else None


def _refresh_shiori(body, marks):
    """把编好的近况里的手边备忘（及旧版未落库）换成此刻最新的 marks：刚夹完栞下一次开会话立即可见。"""
    secs = [p for p in re.split(r"\n\n(?=### )", body) if not p.startswith((SHIORI_HEAD, "### 未落库"))]
    if marks:
        block = "\n".join([SHIORI_HEAD, *marks])
        idx = 1 if secs and secs[0].startswith("### 反射") else 0
        secs.insert(idx, block)
    return "\n\n".join(secs).strip()


def read(ws, home=None, host=None, conn=None):
    """手记推送用：编好的项目现状，带编好的时刻，去掉这个宿主自己给了的节（HOST_GIVES）；没有就返回 ""。"""
    got = _read_stamped((home or _out()) / f"{ws}.md")
    if not got:
        return ""
    at, body = got
    if home is None:
        body = _refresh_shiori(body, _shiori(ws, conn=conn))
    drop = HOST_GIVES.get(host, ())
    if drop:
        body = "\n\n".join(filter(None, (_given(p, drop) for p in re.split(r"\n\n(?=### )", body)))).strip()
    return f"## 近况（{ws}，{at:%m-%d %H:%M} 编）\n\n{body}" if at else f"## 近况（{ws}）\n\n{body}"


def fallback(ws, conn=None):
    """没有手写 workspace-status/<工作区>.md（或还没编出 status/<工作区>.md）的工作区：
    照常送达环境级反射和该工作区的手边备忘栞，不再因缺手写近况源而丢失（2026-11-19）。"""
    if not ws:
        return ""
    from .. import reflex
    own = conn is None
    if own:
        try:
            from .. import library
            conn = library()
        except Exception:
            conn = None
    try:
        parts = []
        ref = reflex.section(conn=conn)
        if ref:
            parts.append("\n".join(ref))
        marks = _shiori(ws, conn=conn)
        if marks:
            parts.append("\n".join([SHIORI_HEAD, *marks]))
        return f"## 近况（{ws}）\n\n" + "\n\n".join(parts) if parts else ""
    finally:
        if own and conn is not None and hasattr(conn, "close"):
            conn.close()


def workspaces():
    """有手写部分的工作区。"""
    return sorted(p.stem for p in SOURCES.glob("*.md"))


if __name__ == "__main__":       # python3 -m mh.synapse.push.status services <名字…>：服务机经 ssh 来问本机装着的服务
    import json
    import sys
    if sys.argv[1:2] == ["services"]:
        print(json.dumps(_local_services(sys.argv[2:]), ensure_ascii=False))
