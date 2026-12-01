"""占用（runbook G1，2026-11-30）：本机受调度账户里不能一起跑的任务，先到先得排队，到检查点让出。

注册写在实例配置的任务负载表 [load] 里，任务不用自己包命令（格式见 instance.example.toml）：
- [load.tasks.<名>]：match（正则，认命令行；匹配上的进程连同它下面的整棵树算一个任务，它的上级没匹配上才算树根），
  unload（true：和它冲突的任务拿到时，先把 [show].local_model 的 router 上装着的模型卸掉），其余给人看（note、measured、checkpoints）。
- [[load.conflicts]]：tasks = [甲, 乙]，哪几个不能一起跑；同名写两遍表示同名的也互挡。case 指向案例。
- users：受调度的账户（默认运行看守的账户）；external：只读的账户，负载记进状态，不调度（11-30：用户自己的账户不受限）。
- detect = "router"（本地模型那一项）：看守替直接调 router 的会话拿高优先级的票，空闲满 idle_minutes（默认 5）撤票。
- unregistered_mb：受调度账户里不在任务树下、RSS 超过它（MB）的进程记成“未注册”，先只记（runbook G1）；ignore（正则）除外：常驻服务、宿主。

排队：数据目录 run/holds/ 下一张票一个文件，票里的 seq（排队时刻）定先后；被前面冲突的票挡着就等，排着的也挡
（不让插队）；进程不在了票就作废。看守（`mh rhythm --hold`，常驻服务 memory-harness-hold）每几秒看一遍进程：
新出现的任务树补票；挡着的树 SIGSTOP。看守在 run/holds/stopped 记下暂停的进程及其启动时刻，
脱离排队的树或轮到了就按这份记录 SIGCONT，看守重启也能接上。
检查点：一棵树跑完就让出，下一棵重新排队，所以 CI 一步、脚本里一条 cargo 都天然是检查点；在一个进程里循环很久的
（Python 里逐项调本地模型）用 `with hold.held("llm", 说明):` 包住，每项后调 `hold.checkpoint()`。
"""
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import NamedTuple

from ..engram.store import HOME
from ..engram.store.instance import LOAD, SHOW, _dir

ROOT = HOME / "run" / "holds"
UNREGISTERED = HOME / "holds-unregistered.jsonl"
POLL = 3
_mine = threading.local()          # 本线程 held() 拿着的票


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _write(path, t):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(t, ensure_ascii=False))
    os.replace(tmp, path)          # 别人读到的总是整张票


def tickets(root=None, alive=_alive):
    """排着和占着的票，按 seq 先后；进程不在的票删掉。"""
    return _tickets(root or ROOT, lambda t: alive(t["pid"]))


def _tickets(root, live):
    out = []
    for p in root.glob("*.json") if root.exists() else ():
        try:
            t = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if not live(t):
            p.unlink(missing_ok=True)
            continue
        out.append({**t, "file": p.name})
    return sorted(out, key=lambda t: (t["seq"], t["file"]))


def conflict(a, b, table=None):
    table = LOAD if table is None else table
    return any({a, b} == set(c["tasks"]) or (a == b and c["tasks"].count(a) > 1)
               for c in table.get("conflicts", ()))


def _ahead(t, me):
    """t 排在 me 前面：先来的；高优先级的（直接调本地模型的会话）排在所有普通票前面。"""
    if me is None:
        return True
    hi_t, hi_me = t.get("priority") == "high", me.get("priority") == "high"
    return hi_t > hi_me or (hi_t == hi_me and t["seq"] < me["seq"])


def blockers(task, me=None, root=None, table=None, ts=None):
    """挡着 task 的票：排在 me（自己的票）前面的、冲突的。me 不给就看全部（问“现在能不能用”）。"""
    ts = tickets(root) if ts is None else ts
    return [t for t in ts if t["file"] != (me or {}).get("file") and _ahead(t, me) and conflict(task, t["task"], table)]


def waiting(me, root=None, table=None):
    """排在 me 后面、和它冲突、还在等的票。"""
    return [t for t in tickets(root) if t["seq"] > me["seq"] and "started" not in t
            and conflict(me["task"], t["task"], table)]


def unload(cfg=None):
    """卸掉 router 上装着的模型；读不到 router 就算了（它本来就没装）。"""
    cfg = SHOW if cfg is None else cfg
    if not cfg.get("local_model"):
        return []
    url = cfg["local_model"].rstrip("/")
    head = {"Content-Type": "application/json",
            "Authorization": "Bearer " + Path(_dir(cfg["local_model_key"])).read_text().strip()}
    try:
        d = json.load(urllib.request.urlopen(urllib.request.Request(url + "/models", headers=head), timeout=15))
        ids = [m["id"] for m in d.get("data", []) if (m.get("status") or {}).get("value") == "loaded"]
        for i in ids:
            urllib.request.urlopen(urllib.request.Request(url + "/models/unload", json.dumps({"model": i}).encode(),
                                                          headers=head, method="POST"), timeout=60)
        return ids
    except (OSError, ValueError):
        return []


def _unloads(task, table):
    tasks = table.get("tasks", {})
    return any(tasks.get(o, {}).get("unload") and conflict(task, o, table) for o in tasks)


def say(t):
    return f"{t['task']}（{t.get('why') or '没写说明'}，pid {t['pid']}，" + \
        (f"{time.strftime('%H:%M', time.localtime(t['started']))} 起占着）" if "started" in t else "排着）")


# ---- 在一个进程里循环很久的任务：held() + checkpoint() ----

class _Ticket:
    def __init__(self, path, t, table, log, poll, run_unload):
        self.path, self.t, self.table, self.log, self.poll, self.run_unload = path, t, table, log, poll, run_unload

    def _me(self):
        return {**self.t, "file": self.path.name}

    def wait(self):
        said, since = None, time.time()
        while (bs := blockers(self.t["task"], self._me(), self.path.parent, self.table)):
            if said != bs[0]["file"]:
                print(f"[hold] {self.t['task']} 等 {say(bs[0])}", file=self.log, flush=True)
                said = bs[0]["file"]
            time.sleep(self.poll)
        if said:
            print(f"[hold] {self.t['task']} 拿到了，等了 {round((time.time() - since) / 60, 1)} 分钟", file=self.log, flush=True)
        self.t["started"] = time.time()
        _write(self.path, self.t)
        if _unloads(self.t["task"], self.table) and (ids := self.run_unload()):
            print(f"[hold] 卸掉了本地模型 {'、'.join(ids)}", file=self.log, flush=True)

    def checkpoint(self):
        ws = waiting(self._me(), self.path.parent, self.table)
        if not ws:
            return False
        print(f"[hold] {self.t['task']} 到了检查点，让给 {say(ws[0])}", file=self.log, flush=True)
        self.t.pop("started", None)
        self.t["seq"] = time.time_ns()
        _write(self.path, self.t)
        self.wait()
        return True


@contextlib.contextmanager
def held(task, why="", root=None, table=None, log=sys.stderr, poll=POLL, run_unload=unload):
    """排队、拿到后进入；里面调 checkpoint()。负载表里没有的任务不排队。"""
    root, table = root or ROOT, LOAD if table is None else table
    if task not in table.get("tasks", {}):
        print(f"[hold] 负载表里没有 {task}，不排队直接跑", file=log)
        yield None
        return
    root.mkdir(parents=True, exist_ok=True)
    seq = time.time_ns()
    t = {"task": task, "why": why, "pid": os.getpid(), "seq": seq}
    path = root / f"{seq}-{os.getpid()}-{threading.get_ident()}.json"
    _write(path, t)
    ticket = _Ticket(path, t, table, log, poll, run_unload)
    prev, _mine.ticket = getattr(_mine, "ticket", None), ticket
    try:
        ticket.wait()
        yield ticket
    finally:
        _mine.ticket = prev
        path.unlink(missing_ok=True)


def checkpoint():
    """检查点：后面有冲突的在等就让出、排到队尾，轮到了返回 True；没人等、不在 held() 里返回 False。"""
    ticket = getattr(_mine, "ticket", None)
    return ticket.checkpoint() if ticket else False


# ---- 看守：按负载表认进程树、补票、暂停和继续 ----

def _secs(s):
    n = 0.0
    for part in s.replace("-", ":").split(":"):
        n = n * 60 + float(part)
    return n


class Process(NamedTuple):
    ppid: int
    uid: int
    rss_kb: int
    cmd: str
    cpu: float
    born: str
    state: str

    @property
    def stopped(self):
        return self.state[0] in "Tt"


def ps():
    """一次取全机的进程；PID 和绝对启动时刻一起认一个进程。"""
    out = subprocess.run(["/bin/ps", "-Ao", "pid=,ppid=,uid=,rss=,time=,stat=,lstart=,command="],
                         env={**os.environ, "LC_ALL": "C", "TZ": "UTC0"}, capture_output=True,
                         text=True, errors="replace", timeout=20, check=True).stdout
    procs = {}
    for line in out.splitlines():
        f = line.split(None, 11)
        if len(f) == 12 and f[0].isdigit():
            try:
                procs[int(f[0])] = Process(int(f[1]), int(f[2]), int(f[3]), f[11], _secs(f[4]), " ".join(f[6:11]), f[5])
            except ValueError:
                continue
    if os.getpid() not in procs:
        raise RuntimeError("ps 快照缺少看守自己的进程，保留票和暂停记录")
    return procs


def loaded(cfg=None):
    """router 上装着的模型；读不到给空。"""
    cfg = SHOW if cfg is None else cfg
    if not cfg.get("local_model"):
        return []
    url = cfg["local_model"].rstrip("/")
    head = {"Authorization": "Bearer " + Path(_dir(cfg["local_model_key"])).read_text().strip()}
    try:
        d = json.load(urllib.request.urlopen(urllib.request.Request(url + "/models", headers=head), timeout=10))
        return [m["id"] for m in d.get("data", []) if (m.get("status") or {}).get("value") == "loaded"]
    except (OSError, ValueError):
        return []


def _uids(names):
    import pwd
    out = set()
    for n in names:
        try:
            out.add(pwd.getpwnam(n).pw_uid)
        except KeyError:
            pass
    return out


def _task_of(cmd, table):
    return next((n for n, t in table.get("tasks", {}).items() if t.get("match") and re.search(t["match"], cmd)), None)


def roots(procs, uids, table):
    """受调度账户里的任务树根：{pid: 任务}。上级里已经有匹配上的，就不另算一棵。"""
    hit = {pid: _task_of(p[3], table) for pid, p in procs.items() if p[1] in uids}
    hit = {pid: t for pid, t in hit.items() if t}
    out = {}
    for pid, task in hit.items():
        up, seen = procs[pid][0], set()
        while up in procs and up not in seen and up not in hit:
            seen.add(up)
            up = procs[up][0]
        if up not in hit:
            out[pid] = task
    return out


def subtree(procs, root):
    kids = {}
    for pid, p in procs.items():
        kids.setdefault(p[0], []).append(pid)
    out, todo = [], [root]
    while todo:
        pid = todo.pop()
        out.append(pid)
        todo.extend(kids.get(pid, ()))
    return out


class Watch:
    """一遍 tick()：补票、按先后暂停或放行、记未注册的大负载。"""

    def __init__(self, root=None, table=None, log=sys.stderr, ps=ps, kill=os.kill, run_unload=unload,
                 uids=None, unregistered=None, loaded=loaded, clock=time.time):
        self.root, self.table = root or ROOT, LOAD if table is None else table
        self.log, self.ps, self.kill, self.run_unload = log, ps, kill, run_unload
        self.uids = uids if uids is not None else (_uids(self.table["users"]) if self.table.get("users") else {os.getuid()})
        self.unregistered = unregistered or UNREGISTERED
        self.stopped_file = self.root / "stopped"     # 独立于票：树根退出、票被清掉，仍要恢复活着的成员
        self.noted = set()
        self.loaded, self.clock = loaded, clock
        self.cpu, self.active = {}, {}          # 直接会话：模型子进程 pid → 上一遍的累计 CPU、最后一次在干活的时刻

    def _signal(self, pid, sig):
        try:
            self.kill(pid, sig)
            return True
        except ProcessLookupError:
            return False
        except PermissionError as e:
            print(f"[hold] {sig.name} pid {pid}：{e}", file=self.log, flush=True)
            return False

    def _read_stopped(self, ts, procs):
        """读取本看守负责恢复的 PID → 启动时刻，接手旧树票时补上仍可辨认的成员。"""
        try:
            stopped = {int(pid): born for pid, born in json.loads(self.stopped_file.read_text()).items()}
        except FileNotFoundError:
            stopped = {}
        for t in ts:
            if not t.get("tree") or "born" in t:
                continue
            # 旧看守暂停过的排队树还在原处时，升级可接回这部分成员。
            root = t["pid"]
            if "started" not in t and procs[root].stopped:
                for pid in subtree(procs, root):
                    p = procs[pid]
                    if p.uid in self.uids and p.stopped:
                        stopped[pid] = p.born
                _write(self.stopped_file, stopped)
            t["born"] = procs[root].born
            _write(self.root / t["file"], {k: v for k, v in t.items() if k != "file"})
        return stopped

    def _sync_stopped(self, queued, stopped):
        """仍属于排队树的成员停住，其余由看守停下的成员恢复。返回成功发出 CONT 的 PID。"""
        resumed = set()
        if not queued and not stopped:
            return resumed
        procs = self.ps()     # 查 router、卸模型可能等几秒；发信号前重看进程和父子关系
        wanted = {}
        for root, born in queued.items():
            if root not in procs or procs[root].born != born:
                continue
            for pid in subtree(procs, root):
                p = procs[pid]
                if p.uid in self.uids and (not p.stopped or stopped.get(pid) == p.born):
                    wanted[pid] = p.born

        # STOP 前先落盘；CONT 后才销账。两步间看守被重启，下一遍仍有完整的恢复名单。
        recorded = stopped | wanted
        if recorded != stopped:
            _write(self.stopped_file, recorded)
        keep = wanted.copy()
        for pid in wanted:
            if not procs[pid].stopped and not self._signal(pid, signal.SIGSTOP):
                del keep[pid]
        for pid, born in stopped.items():
            p = procs.get(pid)
            if pid not in wanted and p and p.born == born and p.uid in self.uids:
                if self._signal(pid, signal.SIGCONT):
                    resumed.add(pid)
                else:
                    keep[pid] = born      # 存活的进程下轮再试
        if keep != recorded:
            if keep:
                _write(self.stopped_file, keep)
            else:
                self.stopped_file.unlink(missing_ok=True)
        return resumed

    def tick(self):
        self.root.mkdir(parents=True, exist_ok=True)
        sampled = time.time_ns()
        procs = self.ps()

        def live(t):
            p = procs.get(t["pid"])
            if p is None:
                return not t.get("tree") and t["seq"] >= sampled    # held() 可能在 ps 之后刚领票
            if t.get("tree") and "born" not in t:                   # 旧树票只有命令行摘要
                return p.uid in self.uids and p.cmd[:120] == t.get("why")
            return "born" not in t or t["born"] == p.born

        ts = _tickets(self.root, live)
        stopped = self._read_stopped(ts, procs)
        self._direct(procs, ts)
        ts = _tickets(self.root, live)
        mine = {t["pid"] for t in ts}
        for pid, task in sorted(roots(procs, self.uids, self.table).items()):
            if pid not in mine:
                seq = time.time_ns()
                _write(self.root / f"{seq}-{pid}.json", {"task": task, "why": procs[pid].cmd[:120], "pid": pid,
                                                         "seq": seq, "tree": True, "born": procs[pid].born})
        ts = _tickets(self.root, live)
        queued = {}
        for t in ts:
            if not t.get("tree") or "started" in t:
                continue
            pid = t["pid"]
            if bs := blockers(t["task"], t, table=self.table, ts=ts):
                queued[pid] = t["born"]
                if pid not in stopped and not procs[pid].stopped:
                    print(f"[hold] 暂停 {say(t)}，等 {say(bs[0])}", file=self.log, flush=True)
                continue
            if _unloads(t["task"], self.table) and (ids := self.run_unload()):
                print(f"[hold] 卸掉了本地模型 {'、'.join(ids)}", file=self.log, flush=True)
            t["started"] = time.time()
            _write(self.root / t["file"], {k: v for k, v in t.items() if k != "file"})
        resumed = self._sync_stopped(queued, stopped)
        for t in ts:
            if t.get("tree") and "started" in t and t["pid"] in resumed:
                print(f"[hold] 继续 {say(t)}", file=self.log, flush=True)
        self._note(procs, ts)

    def _direct(self, procs, ts):
        """直接调本地模型的会话（不经 mh，11-30：高优先级）：router 装着模型、它的子进程还在用 CPU，就替它拿一张
        高优先级的票，排着的、新来的冲突任务都排到它后面；空闲满 idle_minutes 或模型卸了（子进程退出）就撤票。
        跑着的任务不抢：暂停腾不出内存，还会弄坏带计时的测试。"""
        task = next((n for n, t in self.table.get("tasks", {}).items() if t.get("detect") == "router"), None)
        if not task:
            return
        idle = float(self.table["tasks"][task].get("idle_minutes", 5)) * 60
        now, have = self.clock(), {t["pid"]: t for t in ts if t.get("priority") == "high"}
        ids = self.loaded() if any("llama-server" in p[3] for p in procs.values()) else []
        pids = {pid: i for i in ids for pid, p in procs.items() if "llama-server" in p[3] and re.search(rf"--alias {re.escape(i)}( |$)", p[3])}
        for pid, model in pids.items():
            cpu = procs[pid][4] if len(procs[pid]) > 4 else 0
            if pid not in self.cpu or cpu - self.cpu[pid] >= 0.2:
                self.active[pid] = now
            self.cpu[pid] = cpu
            busy = now - self.active[pid] < idle
            if busy and pid not in have:
                seq = time.time_ns()
                _write(self.root / f"{seq}-{pid}.json", {"task": task, "why": f"直接调本地模型 {model}", "pid": pid, "seq": seq,
                                                          "started": now, "priority": "high"})
                print(f"[hold] 有会话在直接用本地模型 {model}，排着的冲突任务往后排", file=self.log, flush=True)
            elif not busy and pid in have:
                (self.root / have[pid]["file"]).unlink(missing_ok=True)
                print(f"[hold] 本地模型 {model} 空闲 {round(idle / 60)} 分钟，放行排着的任务", file=self.log, flush=True)
        for pid in set(self.cpu) - set(pids):
            self.cpu.pop(pid, None)
            self.active.pop(pid, None)

    def _note(self, procs, ts):
        """受调度账户里不在任何任务树下、RSS 超过 unregistered_mb 的进程：每个 pid 记一次（ignore 正则除外：服务、宿主）。"""
        limit = int(self.table.get("unregistered_mb", 0)) << 10
        if not limit:
            return
        covered = set()
        for t in ts:
            if t["pid"] in procs:
                covered.update(subtree(procs, t["pid"]))
        skip = self.table.get("ignore")
        for pid, p in procs.items():
            if (p[1] in self.uids and p[2] >= limit and pid not in covered and pid not in self.noted
                    and not (skip and re.search(skip, p[3]))):
                self.noted.add(pid)
                with open(self.unregistered, "a") as f:
                    f.write(json.dumps({"at": time.time(), "pid": pid, "rss_mb": p[2] >> 10, "cmd": p[3][:300]},
                                       ensure_ascii=False) + "\n")
        self.noted &= set(procs)


def watch(log=sys.stderr, poll=POLL):
    from . import lock

    w = Watch(log=log)
    w.root.mkdir(parents=True, exist_ok=True)
    held_lock = lock("watch", w.root)
    if held_lock is None:
        print("[hold] 看守已经在运行", file=log, flush=True)
        return
    print(f"[hold] 看守起来了：任务 {'、'.join(w.table.get('tasks', {})) or '（表里没有）'}", file=log, flush=True)
    while True:
        try:
            w.tick()
        except Exception as e:                       # noqa: BLE001 一遍出错不退，下一遍接着看
            print(f"[hold] 出错：{e}", file=log, flush=True)
        time.sleep(poll)


def external(table=None, procs=None):
    """只读账户的负载：[(账户, RSS GB)]。"""
    table = LOAD if table is None else table
    procs = ps() if procs is None else procs
    out = []
    for name in table.get("external", ()):
        uids = _uids([name])
        out.append((name, round(sum(p[2] for p in procs.values() if p[1] in uids) / (1 << 20), 1)))
    return out


def text(root=None, table=None):
    lines = [say(t) for t in tickets(root)] or ["没有占着、排着的任务"]
    lines += [f"{n} 账户（只读）：RSS {gb} G" for n, gb in external(table)]
    return "\n".join(lines)
