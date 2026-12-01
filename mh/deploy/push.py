"""原文推送：客户端把宿主会话原文推到服务机的 ~ 下同样的相对位置（design/deploy/设计.md“安装器”）。

    python3 -m mh deploy push [--once]      # 常驻：Linux 上用 inotify 监听变化（防抖 2s + 5 分钟兜底），别处每 INTERVAL 秒推一次

服务机从 forward.toml 读（和宿主入口转发同一台）。推的是采集来源的目录（migrate.source_roots），按相对家目录的路径；
本机没有的目录不推。
只推不删：服务机上的文件（它自己的会话、以前推过的）一概不碰（2026-11-26）。
两边会同名的不覆盖服务机那份（2026-12-01）：单个的库（agy 的会话摘要）拍快照、按客户端另起名字推；宿主自己的记忆目录不推。
空会话（打开了还没开口的）不推；同一个进程每小时顺带清一次本机的空会话（clean，2026-11-27），规则见 engram/observe/clean。
"""
import ctypes
import os
import re
import select
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

INTERVAL = 60
CLEAN_EVERY = 3600                  # 顺带清客户端空会话的间隔
FALLBACK = 300                     # inotify 模式下兜底全量同步间隔（新建深层子目录等）
DEBOUNCE = 2.0                      # 连续写入防抖：合并成一次 rsync
# 来源目录里属于这台机器宿主自己、两边路径相同时会盖掉服务机那份、采集又不读的：不推。相对来源目录
HOST_OWN = {".claude/projects": ("*/memory",)}
SSH = "ssh -o BatchMode=yes -o ConnectTimeout=5 -o ControlMaster=auto -o ControlPath=~/.ssh/cm-mh-%C -o ControlPersist=600"
_IN_MASK = 0x00000002 | 0x00000008 | 0x00000080 | 0x00000100   # MODIFY | CLOSE_WRITE | MOVED_TO | CREATE


def _watch_dirs(roots):
    """要监听的目录（根 + 现有子目录）。"""
    out = []
    for r in roots:
        if not r.is_dir():
            continue
        out.append(r)
        for cur, dirs, _ in os.walk(r):
            for d in dirs:
                out.append(Path(cur) / d)
    return out


class _Inotify:
    """纯标准库 ctypes 调 Linux inotify（不引入第三方依赖）；非 Linux 或不可用时抛 OSError。"""
    def __init__(self, roots):
        if not sys.platform.startswith("linux"):
            raise OSError("not linux")
        self._libc = ctypes.CDLL("libc.so.6", use_errno=True)
        self.fd = self._libc.inotify_init1(0o0004000 | 0o2000000)   # IN_NONBLOCK | IN_CLOEXEC
        if self.fd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1 failed")
        self._watched = set()
        self.refresh(roots)

    def refresh(self, roots):
        for d in _watch_dirs(roots):
            s = str(d)
            if s not in self._watched:
                if self._libc.inotify_add_watch(self.fd, os.fsencode(s), _IN_MASK) >= 0:
                    self._watched.add(s)

    def wait(self, timeout, debounce=DEBOUNCE):
        """等任意变化（返回 True）或超时（返回 False）；有变化后短等 debounce 合并连续写。"""
        r, _, _ = select.select([self.fd], [], [], timeout)
        if not r:
            return False
        deadline = time.monotonic() + debounce
        while True:
            try:
                while os.read(self.fd, 65536):
                    pass
            except BlockingIOError:
                pass
            left = deadline - time.monotonic()
            if left <= 0:
                return True
            if not select.select([self.fd], [], [], left)[0]:
                return True

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


def client_name():
    return re.sub(r"[^A-Za-z0-9_-]", "-", socket.gethostname().split(".")[0]) or "client"


def snapshot(src, out):
    """SQLite 库拍成完整的单个文件（连 -wal 里还没并回去的内容）。原样拷库和 -wal 时，宿主一退出 -wal 就没了，
    服务机上却还留着旧的那份，读出来是旧内容。"""
    source = sqlite3.connect(f"file:{quote(str(src))}?mode=ro", uri=True, timeout=5)
    try:
        copy = sqlite3.connect(out)
        try:
            source.backup(copy)
            copy.execute("PRAGMA journal_mode=delete")
        finally:
            copy.close()
    finally:
        source.close()


def commands(server, roots, home=None, skip=None, stage=None, client=None, log=sys.stdout):
    """→ 要跑的命令（列表的列表）：先在服务机上建好目录，再逐个 rsync。skip：root → 相对它、这次不推的路径（空会话）。
    stage：放快照的临时目录（单个库文件要用）；client：快照在服务机上的名字里认客户端的那一段。拍不成的库这次不推，
    返回的列表里放一个 None。"""
    home = Path(home or Path.home())
    dirs = [Path(r) for r in roots if Path(r).is_dir()]
    # 单独点名的文件。库（来源模块的 ORIGINALS，如 agy 的 conversation_summaries.db）服务机自己、别的客户端都有同名的一份
    files = [Path(r) for r in roots if Path(r).is_file()]
    if not dirs and not files:
        return []
    rels = [str(r.relative_to(home)) for r in dirs]
    frels = [str(f.parent.relative_to(home)) for f in files]
    mk = ["ssh", *SSH.split()[1:], server, "mkdir -p " + " ".join(dict.fromkeys(rels + frels))]
    out = [mk]
    for r, rel in zip(dirs, rels):
        left = [*sorted((skip or {}).get(r, ())), *HOST_OWN.get(rel, ())]
        out.append(["rsync", "-a", *[f"--exclude=/{x}" for x in left], "-e", SSH, f"{r}/", f"{server}:{rel}/"])
    for i, (f, rel) in enumerate(zip(files, frels)):
        if f.suffix != ".db":
            out.append(["rsync", "-a", "-e", SSH, str(f), f"{server}:{rel}/"])
            continue
        name = f"{f.stem}.mh-{client or client_name()}{f.suffix}"
        copy = Path(stage) / str(i) / name
        copy.parent.mkdir(parents=True, exist_ok=True)
        try:
            snapshot(f, copy)
        except sqlite3.Error as e:
            print(f"推送失败：{f} 拍快照不成：{str(e)[:200]}", file=log, flush=True)
            out.append(None)
            continue
        out.append(["rsync", "-a", "-c", "-e", SSH, str(copy), f"{server}:{rel}/{name}"])
    return out


def _skip(roots, log):
    """空会话不推（2026-11-27）：出错就照常全推，不挡推送。"""
    from ..engram.observe import clean as c
    try:
        return c.excludes(roots)
    except Exception as e:                                  # noqa: BLE001
        print(f"判空会话失败，这次全推：{str(e)[:200]}", file=log, flush=True)
        return {}


def once(server, log=sys.stdout):
    from .migrate import source_roots
    rc = 0
    roots = source_roots()
    with tempfile.TemporaryDirectory(prefix="mh-push-") as stage:
        for cmd in commands(server, roots, skip=_skip(roots, log), stage=stage, log=log):
            if cmd is None:
                rc = rc or 1
                continue
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode:
                rc = r.returncode
                print(f"推送失败（{r.returncode}）：{' '.join(cmd[-2:])}：{(r.stderr or r.stdout).strip()[:300]}",
                      file=log, flush=True)
    return rc


def clean(log=sys.stdout):
    """顺带清客户端上的空会话（engram/observe/clean.clean_client；2026-11-27）：本机判、本机删，规则和服务机清自己的一样；
    空会话推送时就跳过了，服务机上没有它的镜像。出错只记一行，不挡推送。"""
    from ..engram.observe import clean as c
    from .migrate import source_roots
    try:
        got = c.clean_client(source_roots(), apply=True)
    except Exception as e:                                  # noqa: BLE001
        print(f"清理空会话失败：{str(e)[:200]}", file=log, flush=True)
        return
    if got:
        print(f"清理空会话 {len(got)} 个：" + "、".join(f"{s}:{i[:12]}" for s, i, _ in got), file=log, flush=True)


def main(argv):
    if argv not in ([], ["--once"]):              # 认不得的参数（--help 也是）：别当成不带参数起常驻
        raise SystemExit(__doc__)
    from ..synapse.hosts import forward
    from .migrate import source_roots
    cfg = forward.config()
    if not cfg or not cfg.get("ssh"):
        raise SystemExit(f"没有转发配置（{forward.CONFIG}）：先 install client --server <服务机>")
    if "--once" in argv:
        raise SystemExit(once(cfg["ssh"]))
    try:
        watcher = _Inotify(source_roots())
    except OSError:
        watcher = None
    last_clean = 0.0
    try:
        while True:
            once(cfg["ssh"])
            if time.time() - last_clean >= CLEAN_EVERY:
                last_clean = time.time()
                clean()
            if watcher is not None:
                watcher.refresh(source_roots())
                watcher.wait(FALLBACK)
            else:
                time.sleep(INTERVAL)
    finally:
        if watcher is not None:
            watcher.close()
