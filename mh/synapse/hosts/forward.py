"""宿主入口转给 mh 服务那台机器（服务化试跑，2026-11-25）：宿主这边的钩子、MCP 照旧起 `python3 …`，
入口一开头调 maybe()；本机有转发配置就原样 exec 成 `ssh <服务机> python3 …`，标准输入输出、退出码都穿过去。

- 转发配置：`~/.config/memory-harness/forward.toml`（不在实例配置里：服务机自己的实例配置不能有它，免得转个圈）。
  ssh = "server"（ssh 别名）、repo = "memory-harness"（服务机上的检出，相对它的家目录；默认就是这个）、
  python = "/opt/homebrew/bin/python3"、device = "laptop"（这台叫什么）。删掉文件就回到本机跑。
  服务机用它自己的家目录（数据目录、实例配置、原文都在那边的 ~ 下，design/deploy）；本机命令行里指向本仓库的路径
  换成相对检出的路径，不要求两边同路径（11-25 改：之前靠同路径的 HOME）。
- 只用标准库，钩子脚本在 -I -S 下按路径载入它。
- 服务机要知道的本机状态由环境变量带过去：MH_HOST_PID（往上找到的 claude 进程，带设备名，MCP 和 SessionStart
  靠它认会话，hosts/claude.py）、MH_DEVICE，和宿主给的几个 CLAUDE_CODE_* 变量。
- 连不上：ssh 自己报错退出（255），宿主照常显示钩子出错、不挡用户（不静默）。"""
import json
import os
import shlex
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]       # 本机的仓库根
CONFIG = Path.home() / ".config/memory-harness/forward.toml"
PASS_ENV = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_PROJECT_DIR", "CLAUDE_CODE_ENTRYPOINT", "CODEX_THREAD_ID", "PYTHONPATH")
SSH_OPTS = ["-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", "-o", "ServerAliveInterval=15",
            "-o", "ControlMaster=auto", "-o", "ControlPath=~/.ssh/cm-mh-%C", "-o", "ControlPersist=600"]
RELAY_PATHS = ('$HOME/local/mh-tools/relay/mh-relay', '/usr/local/mh-tools/relay/mh-relay')


def config(path=CONFIG):
    if os.environ.get("MH_NO_FORWARD"):
        return None
    try:
        import tomllib
        return tomllib.loads(path.read_text())
    except (OSError, ValueError, ImportError):
        return None


def _claude_pid():
    """往上找第一个叫 claude 的进程（同 hosts/claude.host_pid，这里不 import mh）；只看 /proc，找不到给 0。"""
    pid = os.getppid()
    for _ in range(8):
        if pid <= 1:
            return 0
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            name, rest = stat[stat.index("(") + 1:stat.rindex(")")], stat[stat.rindex(")") + 2:].split()
        except (OSError, ValueError, IndexError):
            return 0
        if name == "claude":
            return pid
        pid = int(rest[1])
    return 0


def _remote_arg(a, repo=REPO):
    """本机仓库里的路径 → 相对服务机检出的路径（远端先 cd 进检出）；别的原样。"""
    root = str(repo)
    if a == root:
        return "."
    return a[len(root) + 1:] if a.startswith(root + "/") else a


def _mcp_host(argv):
    """是不是 MCP 入口 → 宿主名（codex / agy / "" 表示默认 claude 等），不是返回 None。"""
    for i, a in enumerate(argv[1:], 1):
        if a == "-m" and i + 1 < len(argv):
            mod, rest = argv[i + 1], argv[i + 2:]
            if mod == "mh.synapse.pull.mcp":
                return ""
            if mod.startswith("mh.synapse.hosts.") and rest == ["mcp"]:
                return mod.rsplit(".", 1)[-1]
    return None


def _hook_action(argv):
    """是不是可交常驻服务代跑的钩子 → action 名，不是返回 None。"""
    for i, a in enumerate(argv[1:], 1):
        if a == "-m" and i + 1 < len(argv):
            mod, rest = argv[i + 1], argv[i + 2:]
            if mod == "mh" and rest == ["inject"]:
                return "inject"
            if mod == "mh.synapse.push.associate" and not rest:
                return "associate"
            if mod == "mh.synapse.hosts.codex" and rest in (["start"], ["associate"]):
                return f"codex-{rest[0]}"
    return None


def command(cfg, argv, env=os.environ, repo=REPO):
    """→ ssh 的参数表。argv 是本机 python 的完整命令行（sys.orig_argv）：解释器换成服务机的，指向本仓库的路径换成相对检出的。
    MCP 和高频钩子（inject / associate）在服务机有 mh-relay 时直接经 relay 连常驻服务，不在服务机另起 Python；没装 relay 照旧 exec 原命令。"""
    device = cfg.get("device", "client")
    pid = _claude_pid()
    sets = {"MH_DEVICE": device, "MH_CLIENT_HOME": str(Path.home()), **({"MH_HOST_PID": f"{device}-{pid}"} if pid else {}),
            **{k: env[k] for k in PASS_ENV if env.get(k)}}
    sets.pop("PYTHONPATH", None) if env.get("PYTHONPATH") == str(repo) else None      # 指向本机仓库的不带过去（远端 cd 进检出就有）
    host = _mcp_host(argv)
    hook = None if host is not None else _hook_action(argv)
    if host is not None:
        if "--shared" in argv:
            sets["MH_MCP_SHARED"] = "1"
        else:
            sets["MH_CLIENT_CWD"] = os.getcwd()
    if host:
        sets["MH_HOST"] = host
        sets.pop("CLAUDE_CODE_SESSION_ID", None)          # 启动非 Claude 宿主的背景会话号不带过去（同 codex/agy 入口）
    env_str = " ".join(f"{k}={shlex.quote(v)}" for k, v in sets.items())
    py_cmd = shlex.join([cfg.get("python", "python3"), *(_remote_arg(a, repo) for a in argv[1:])])
    cd = f"cd {shlex.quote(cfg.get('repo', 'memory-harness'))}"
    if host is not None or hook is not None:
        if cfg.get("relay"):
            probe = f'r={shlex.quote(cfg["relay"])}'
        else:
            probe = f'r="{RELAY_PATHS[0]}"; [ -x "$r" ] || r={RELAY_PATHS[1]}'
        flag = f"--hook {shlex.quote(hook)} " if hook is not None else ""
        remote = f'{cd} && {probe}; if [ -x "$r" ]; then exec env {env_str} "$r" {flag}-- {py_cmd}; else exec env {env_str} {py_cmd}; fi'
    else:
        remote = f"{cd} && exec env {env_str} {py_cmd}"
    return ["ssh", *SSH_OPTS, cfg["ssh"], remote]


MARKS = Path(os.environ.get("MH_HOME", Path.home() / ".local/share/memory-harness")) / "unplugged-sessions.txt"   # 同 store.HOME


def _payload(data):
    """宿主交给钩子的 JSON → (会话目录, 会话号)：目录是 cwd，AGY 是 workspacePaths 的第一个；
    会话号是 session_id，AGY 是 conversationId / sessionId。不是 JSON、字段类型不对的给空。"""
    try:
        raw = json.loads(data or b"{}")
    except ValueError:
        return "", ""
    if not isinstance(raw, dict):
        return "", ""
    paths = raw.get("workspacePaths")
    cwd = raw.get("cwd") or (paths[0] if isinstance(paths, list) and paths else "")
    sid = raw.get("session_id") or raw.get("conversationId") or raw.get("sessionId") or ""
    return (cwd if isinstance(cwd, str) else ""), (sid if isinstance(sid, str) else "")


def _rules():
    """(本机实例配置里有没有 [connect].unplugged, 判定函数)；读不了当没配。"""
    try:
        if str(REPO) not in sys.path:
            sys.path.insert(0, str(REPO))
        from mh.engram.store import instance
        return bool(instance.UNPLUGGED), instance.unplugged
    except Exception:
        return False, (lambda cwd: False)


def mark(session, cwd):
    """把会话号连同命中规则的目录记在客户端；规则改动后按这个目录重判。"""
    if not session or any(ch in session for ch in "/\t\r\n"):
        return
    try:
        if (session, cwd) in _mark_rows(MARKS):
            return
        MARKS.parent.mkdir(parents=True, exist_ok=True)
        with open(MARKS, "a", encoding="utf-8") as f:
            f.write(session + "\t" + json.dumps(cwd, ensure_ascii=False) + "\n")
    except (OSError, ValueError) as e:
        print(f"[mh] 不接 mh 的会话号记不下：{MARKS}：{e}", file=sys.stderr)


def _mark_rows(path):
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return set()
    rows = set()
    for line in filter(None, lines):
        session, sep, raw = line.partition("\t")
        cwd = json.loads(raw) if sep else None
        if sep and (not isinstance(cwd, str) or not cwd):
            raise ValueError("会话号名单中的目录无效")
        rows.add((session, cwd))
    return rows


def marked(path=None):
    configured, unplugged = _rules()
    if not configured:
        return set()
    # 同一会话每个命中过的目录都算；旧的单列名单没有目录，有规则时保守沿用。
    return {session for session, cwd in _mark_rows(path or MARKS) if cwd is None or unplugged(cwd)}


def held(data):
    """名单不可读或配置了规则却认不出目录时，把这次输入留在本机。"""
    configured, unplugged = _rules()
    if not configured:
        return False
    cwd, session = _payload(data)
    if not cwd:
        return True
    if unplugged(cwd):
        mark(session, cwd)
        return True
    try:
        return session in marked()
    except (OSError, ValueError) as e:
        print(f"[mh] 不接 mh 的会话号读不了：{MARKS}：{e}", file=sys.stderr)
        return True


def maybe(argv=None, quiet=None, cwd=None):
    """有转发配置就把这次调用整个换成 ssh（不返回）；没有就什么都不做，原样交回入口。argv：要转的命令行，缺省是本进程的。

    “不接 mh”在出口判（2026-12-07）：会话从哪个目录起的，进 mh 那一刻是确定的，在这里判、不事后推断。
    - quiet：带原文的钩子入口给。先读完标准输入：会话目录在本机名单里（或配了名单却认不出目录），不转发，
      输出 quiet（宿主约定的“不做事”）退出 0，并把会话号记进本机名单（推送按它跳过）；否则把读到的输入放进临时文件
      接回标准输入，再 exec 成 ssh（进程号、信号、退出码都和以前一样）。
    - cwd：按目录起的入口（按会话起的 MCP、mh boot）给，目录在名单里就不转发、交回入口在本机处理。"""
    cfg = config()
    if not cfg or not cfg.get("ssh"):
        return
    if cwd is not None:
        configured, unplugged = _rules()
        if configured and unplugged(cwd):
            return
    cmd = command(cfg, argv or getattr(sys, "orig_argv", [sys.executable, *sys.argv]))
    sys.stdout.flush()
    sys.stderr.flush()
    if quiet is None or sys.stdin is None or sys.stdin.isatty():
        os.execvp("ssh", cmd)
    data = sys.stdin.buffer.read()
    if held(data):
        sys.stdout.write(quiet)
        sys.stdout.flush()
        sys.exit(0)
    import tempfile
    with tempfile.TemporaryFile() as f:      # 读过的输入接回标准输入，再 exec（不留子进程：宿主杀钩子就是杀 ssh）
        f.write(data)
        f.seek(0)
        os.dup2(f.fileno(), 0)
    os.execvp("ssh", cmd)
