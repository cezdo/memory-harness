"""hosts：各宿主的接入（Claude Code、Codex、dsh），适配层，不是过程（design/synapse/设计.md“hosts”）。
- 宿主的入口：Claude Code 和 dsh 调 `python3 -m mh inject`（手记推送）、`-m mh.synapse.push.associate`（联想）、`-m mh.synapse.pull.mcp`
  （拉取）；Codex 经 `-m mh.synapse.hosts.codex`；dsh 的插件在 dsh/，流水经 `-m mh.synapse.track.pushes`。
- 读上下文：各宿主自己的会话记录各一个 read_context（claude.py、codex/、dsh_log.py），返回 (上下文文本, 宿主注入的类型或 None, 找到这一句没有)。
- 这里：认出宿主注入的轮次（不是用户在说话），记下是哪类宿主事件。
"""
import fcntl
import json
import os
import re
import shlex
import shutil
import stat
import sys
import uuid
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[3]
# Apple Silicon、Intel 两处 Homebrew 前缀
BREW_PYTHONS = ("/opt/homebrew/opt/python@3.12/bin/python3.12", "/usr/local/opt/python@3.12/bin/python3.12")
SYSTEM_PYTHON = "/usr/bin/python3"


def python():
    """宿主配置里写的解释器：macOS 上 Homebrew 的 python@3.12（系统的 /usr/bin/python3 是 3.9），别处 /usr/bin/python3；
    都没有或系统的低于 3.11 时，用正在跑安装器的这个。"""
    if sys.platform == "darwin":
        return next((p for p in BREW_PYTHONS if Path(p).exists()), sys.executable)
    system = Path(SYSTEM_PYTHON)
    minor = re.fullmatch(r"python3\.(\d+)", system.resolve().name)
    return str(system) if system.exists() and not (minor and int(minor[1]) < 11) else sys.executable


def read_config(path):
    """读取待修改配置的原文，保留换行；用 None 区分文件不存在和空文件。"""
    try:
        return path.read_bytes().decode()
    except FileNotFoundError:
        return None


def read_json_config(path, *, allow_blank=False):
    """返回同一次读出的原文和 JSON；有些宿主把空文件当成空配置。"""
    original = read_config(path)
    data = {} if original is None or (allow_blank and not original.strip()) else json.loads(original)
    return original, data


def write(path, text, *, original):
    """跟随配置链接，在同目录原子替换。多份安装器串行核对读到的原文，发现配置已变就留给下次重跑。"""
    real = path.resolve()
    real.parent.mkdir(parents=True, exist_ok=True)
    directory = os.open(real.parent, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        mode = stat.S_IMODE(real.stat().st_mode) if real.exists() else None
        tmp = real.with_name(f".{real.name}.mh-{uuid.uuid4().hex}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666 if mode is None else 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(text.encode())
                if mode is not None:
                    os.fchmod(f.fileno(), mode)
            if path.resolve() != real or read_config(path) != original:
                raise ValueError(f"{path} 在安装期间已变，保留当前文件，请重跑")
            if original is None:
                os.link(tmp, real)   # 检查后才出现的文件也不会被覆盖
            else:
                os.replace(tmp, real)
        finally:
            tmp.unlink(missing_ok=True)
    finally:
        os.close(directory)


def link(src, dst, apply, moved=()):
    """宿主目录里放一个指向仓库里 src 的链接；返回要做的说明，已经对了给 None。
    原来指向别处检出里同一个相对路径（仓库搬过家）、或 moved 里它以前的相对路径的链接换掉；别的同名东西不动，抛 FileExistsError。"""
    if dst.is_symlink() and dst.resolve() == src.resolve():
        return None
    note = ""
    foreign = FileExistsError(f"{dst} 已存在且不是指向 {src} 的链接，先看清再处理")
    if dst.is_symlink():
        old, src_ = os.readlink(dst).rstrip("/"), src.resolve()
        places = [*moved, *([src_.relative_to(ROOT).as_posix()] if src_.is_relative_to(ROOT) else [])]
        if not any(old.endswith("/" + p) for p in places):
            raise foreign
        note = f"（原来指向 {old}）"
    elif dst.exists():
        raise foreign
    if apply:
        if dst.is_symlink():
            dst.unlink()
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.symlink_to(src)
    return f"{dst} → {src}{note}"


# —— 认得出哪条命令是本仓库装的：按 shell 参数拆开，整条是安装器写过的形状才算，用户包了一层或参数里提到的不算 ——
class Command(NamedTuple):
    cwd: str | None
    pythonpath: str | None
    relay: str | None
    hook: str | None
    python: str
    args: tuple          # `-m` 后面的模块和参数


def _words(command):
    try:
        return shlex.split(command) if isinstance(command, str) else [str(w) for w in command]
    except ValueError:
        return []


def _is_python(path):
    return re.fullmatch(r"python[\d.]*", Path(path).name) is not None


def parse(command):
    """`[cd 目录 &&] [env] [PYTHONPATH=…] [mh-relay [--hook 名] --] [env PYTHONPATH=…] python -m 模块 …`（命令行或参数表）；
    不是这个形状给 None。"""
    t = _words(command)
    found = {"cwd": None, "pythonpath": None, "relay": None, "hook": None}
    if len(t) > 2 and t[0] == "cd" and t[2] == "&&":
        found["cwd"], t = t[1], t[3:]
    while t:
        if Path(t[0]).name == "env":
            t = t[1:]
        elif t[0].startswith("PYTHONPATH="):
            found["pythonpath"], t = t[0].split("=", 1)[1], t[1:]
        elif Path(t[0]).name == "mh-relay":
            found["relay"], t = t[0], t[1:]
            if t[:1] == ["--hook"] and len(t) > 1:
                found["hook"], t = t[1], t[2:]
            if t[:1] != ["--"]:
                return None
            t = t[1:]
        else:
            break
    if len(t) < 3 or not _is_python(t[0]) or t[1] != "-m":
        return None
    return Command(python=t[0], args=tuple(t[2:]), **found)


def same_program(actual, expected):
    """actual 起得来，而且和 expected 是同一个程序（写法不同的同一个解释器算同一个）。
    只认绝对路径：裸名字在宿主的 PATH 里找到什么，这里看不到。"""
    found = os.path.isabs(actual) and shutil.which(actual)
    return bool(found) and os.path.realpath(found) == os.path.realpath(shutil.which(expected) or expected)


def same_command(actual, expected):
    """配置里的命令是不是现在该有的那条：目录、relay、参数逐项一样，解释器是同一个。"""
    a, e = parse(actual), parse(expected)
    return bool(a and e) and a._replace(python="") == e._replace(python="") and same_program(a.python, e.python)


def _server_module(words):
    """MCP 的启动命令是 `[env] [PYTHONPATH=…] [mh-relay --] [env PYTHONPATH=…] python [-m] mh.synapse.<模块> [mcp]`（本机直接起，
    漏了 -m 的坏写法也算）时给模块名，别的给 None：经 ssh、带别的环境变量、包了一层的是用户自己的。"""
    t = list(words)
    while t and (Path(t[0]).name == "env" or t[0].startswith("PYTHONPATH=") or Path(t[0]).name == "mh-relay"):
        t = t[2:] if Path(t[0]).name == "mh-relay" and t[1:2] == ["--"] else t[1:]
    if not t or not _is_python(t[0]):
        return None
    rest = t[2:] if t[1:2] == ["-m"] else t[1:]
    return rest[0] if rest and rest[0].startswith("mh.synapse.") and rest[1:] in ([], ["mcp"]) else None


def ours_server(entry):
    """MCP 配置里叫 mh 的这一项是不是本仓库装的、可以改：远程的、启动命令不是上面那种样子的是用户的。空项算（没有可丢的）。"""
    if entry.get("type") not in (None, "stdio") or any(k in entry for k in ("url", "serverUrl", "httpUrl")):
        return False
    if not entry.get("command"):
        return True
    return _server_module([str(w) for w in [entry["command"], *entry.get("args", [])]]) is not None


def hook_script(command, scripts):
    """整条是 `python -I -S <scripts 之一> 参数…` 的：给 (解释器, 脚本路径, 参数, 写法对不对)，否则 None。
    早先的安装器不给路径加引号，带空格、引号的检出路径会拆开或解析不了：按那时的原样认出来，写法算坏的。"""
    ends = tuple("/" + s for s in scripts)
    t = _words(command)
    if len(t) >= 4 and _is_python(t[0]) and t[1:3] == ["-I", "-S"] and t[3].startswith("/") and t[3].endswith(ends):
        # 写法对：脚本就是按 shell 要求引好的样子（路径里的 & ; 之类不加引号时，这里拆得开，shell 跑不了）
        return t[0], t[3], tuple(t[4:]), command.endswith(" ".join([shlex.quote(t[3]), *t[4:]]))
    either = "|".join(map(re.escape, scripts))
    old = re.fullmatch(rf"(\S*python[\d.]*) -I -S (/.*?/(?:{either}))((?: [a-z]+)+)", command)
    if not old or re.search(r"\.py |  | [/-]", old[2]):          # 前面还有别的脚本、选项的是用户包的一层
        return None
    return old[1], old[2], tuple(old[3].split()), False


def _unquoted(command, want):
    """就是早先安装器给现在这个路径写出的原文（脚本路径一个字符不差、没加引号）：路径里是什么字符都认。"""
    return bool(re.fullmatch(rf"\S*python[\d.]* -I -S {re.escape(want[1])} {re.escape(' '.join(want[2]))}", command))


def _current(command, want, scripts):
    got = hook_script(command, scripts)
    return bool(got) and got[3] and got[1:3] == want[1:3] and same_program(got[0], want[0])


def has_hook(lists, scripts, command):
    """若干组钩子里有没有现在该有的这一条。"""
    want = hook_script(command, scripts)
    return any(_current(h.get("command", ""), want, scripts) for hs in lists for h in hs)


def repoint(groups, scripts, command):
    """钩子配置里同一个 mh 钩子的别处写法（别的检出、搬家前的位置、没加引号的路径、换掉的解释器）换成 command；
    条件和 handler 其余字段都相同才合并。分组事件传整个组，扁平事件用 [handlers]。返回改了几处。"""
    want = hook_script(command, scripts)
    changed, seen = 0, []
    for group in groups:
        if isinstance(group, dict):
            condition = {k: v for k, v in group.items() if k != "hooks"}
            hs = group.get("hooks", [])
        else:
            condition, hs = {}, group
        kept = []
        for h in hs:
            old = h.get("command", "")
            got = hook_script(old, scripts)
            if (got and got[2] == want[2]) or _unquoted(old, want):
                normalized = dict(h, command=command)
                if (condition, normalized) in seen:
                    changed += 1
                    continue
                seen.append((condition, normalized))
                if not _current(old, want, scripts):
                    h = normalized
                    changed += 1
            kept.append(h)
        hs[:] = kept
    return changed


def relay():
    """mh-relay（design/synapse“常驻服务和 relay”）：工具根下 relay/mh-relay，`mh.deploy install server` 编好放在那；没有给 None。"""
    from ...engram.store.instance import TOOLS
    p = TOOLS / "relay" / "mh-relay"
    return p if p.is_file() else None


def mcp_command(cmd):
    """宿主配置里 MCP 的命令：装了 relay 就在前面加 `mh-relay --`（连上常驻服务就转过去，连不上 exec 原命令），没装原样。"""
    r = relay()
    return [str(r), "--", *cmd] if r else list(cmd)


HOST =(("<task-notification", "后台任务"), ("<command-", "命令"), ("<local-command", "命令输出"), ("<bash-", "shell"),
        ("This session is being continued", "压缩总结"), ("[Request interrupted", "打断"), ("Caveat:", "命令输出"),
        # Orca 重启后自动发来的固定续接提示（2026-11-06）：宿主记成用户消息，不是用户在说话
        ("Orca restarted, which stopped what you were doing", "Orca 重启续接"),
        # 外部脚本/定时任务发起的轮次（2026-10-16）：走 `claude -p` 或 dsh headless 时既没有 isMeta、
        # 也没有 scheduled_task_fire，source.kind 也是 user，只能靠 prompt 自己的约定 —— 开头写「（定时任务」。
        # 这类轮次不是用户在说话，不联想（也不算“同一段对话里给过”），只按宿主事件留一条足迹。
        ("（定时任务", "定时任务（脚本发起）"),
        # codex 自带的自动记忆任务（cwd 是 ~/.codex/memories）：宿主自己起的代理，英文任务提示不是用户的话；
        # 10-26 埋点盘点时 5 段这样的任务贡献了 172 次“查不到的词”里的 75 次
        ("## Memory Writing Agent:", "宿主自动记忆任务"))
# 宿主注入的轮次不做话题联想，但记下是哪类事件：任务完成、定时任务这些时刻，以后可能是函数提醒的触发点
# （“exit 0 ⊬ 结果正确”这类；2026-10-10）

COMMAND = re.compile(r"^(/[\w:-]+(\s|$)|! )")   # 斜杠命令、! 开头的 shell 命令：是命令，不是说话
TAG = re.compile(r"<(status|summary|command-name)>(.*?)</\1>", re.S)

def host_event(text, kind):
    """宿主事件的类型和程序能直接读出的字段（后台任务的状态、摘要；命令名）。"""
    ev = {"kind": kind}
    for k, v in TAG.findall(text):
        ev[k] = v.strip()[:200]
    return ev
