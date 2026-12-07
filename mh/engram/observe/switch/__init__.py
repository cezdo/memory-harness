"""observe 开关：用户在会话里输入 /no-observe，这个会话就不观察；/do-observe 恢复（2026-10-17）。

- 判定是程序：一个会话里最后一次开关说了算，作用于整个会话、observe 的全流程（2026-10-17）：不预览、不读，
  已经产出的 E 也不再交给上一层；开关那一轮本身永远不观察。库只追加：E 不删；已经被 form 读过的，
  关掉时记 withdraw、恢复时记 restore（见 observe.mark_switches），没被 form 读过的两头都不记。
- 都不调用模型：
  - Claude Code、codex：UserPromptSubmit 钩子（hook.py）认出命令，记进数据目录的 observe-switch.jsonl，再拦下这次输入；
    同一个 hook.py 挂在 Stop 上叫醒观察循环（observe 设计“叫醒”）；
    这份记录由采集收成 turn（sources/switch.py），判定只看库。
    命令文件（`mh/skills/<名字>/claude/<名字>.md`、`codex/<名字>/SKILL.md`，2026-11-14 归 `mh/skills/`）留着，让命令出现在补全里；钩子失败时命令照常发给模型，
    会话记录里留下原话（<command-name>/no-observe</command-name>、$no-observe），程序同样认；
  - dsh：插件命令（dsh/，web profile 的 bundle），会话日志里是 command/run，采集记成原话为 /no-observe、没有回复的一轮。
- 只认整条消息就是命令的写法；讨论里提到 /no-observe 不算。
"""
import json
import re
import shlex
import shutil
from datetime import datetime, timezone
from pathlib import Path

from ..sources.switch import SOURCE

HERE = Path(__file__).parent
SKILL = HERE.parents[2] / "skills"      # 命令和 skill 的源文件（2026-11-14 归 mh/skills/）
OLD = ("mh/engram/observe/switch/",)    # 搬家前的位置：宿主里指向它的链接就地换成新的，不并存（11-14）
_CLAUDE = re.compile(r"<command-name>\s*/(no|do)-observe\s*</command-name>")
_PLAIN = re.compile(r"[/$](no|do)-observe")
NAMES = ("no-observe", "do-observe")
SCRIPTS = ("mh/engram/observe/switch/hook.py",)      # 认得出是本模块钩子的脚本位置


def switch(user):
    """这一轮的原话是不是开关：'off'、'on'，不是返回 None。"""
    u = (user or "").strip()
    m = _CLAUDE.search(u) if u.startswith("<command-") else _PLAIN.fullmatch(u)
    return None if not m else ("off" if m.group(1) == "no" else "on")


def when(t):
    try:
        d = datetime.fromisoformat(str(t).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


def states(conn):
    """{(来源, 会话): 'off' | 'on'}：每个出现过开关的会话，最后一次开关的状态（见 latest）。"""
    return {k: v[0] for k, v in latest(conn).items()}


def latest(conn):
    """{(来源, 会话): (状态, 开关那一轮的 turn 编号)}：每个出现过开关的会话，按时间最后一次开关（同一时间按出现的先后）。"""
    return {k: max(v)[2:] for k, v in history(conn).items()}


def history(conn):
    """{(来源, 会话): [(时刻, 先后, 状态, 开关那一轮)]}：每个出现过开关的会话的每次开关。只看库：会话记录里的原话（dsh 的插件命令、钩子没拦下而发给了模型的命令），
    和采集收进来的钩子记录（来源 switch，按宿主的会话文件对上库里的会话，对不上就按“宿主, 会话编号”）。"""
    files = {r["file"]: (r["source"], r["session"]) for r in conn.execute("SELECT source, session, file FROM session_detail")}
    seen = {}
    for n, r in enumerate(conn.execute("""SELECT d.occurrence, d.source, d.session, d.address, s.parent, x.user, o.started
                                          FROM turn_detail d JOIN turn_text x ON x.id=d.text JOIN occurrence o ON o.id=d.occurrence
                                          JOIN session_detail s ON s.source=d.source AND s.session=d.session
                                          WHERE x.user LIKE '%-observe%' ORDER BY d.source, d.session, d.ordinal""")):
        state = switch(r["user"])
        if not state:
            continue
        key = (r["source"], r["session"])
        if r["source"] == SOURCE:
            a = json.loads(r["address"])
            key = files.get(a.get("file")) or (a.get("host"), r["parent"])
        seen.setdefault(key, []).append((when(r["started"]), n, state, r["occurrence"]))
    return seen


def _link(src, dst, apply):
    from ....synapse.hosts import link
    return link(src, dst, apply, moved=[o + "/".join(src.parts[-2:]) for o in OLD])      # 搬家前：<模块>/claude|codex/<名字>


def _hook(path, command, host, event="UserPromptSubmit", backed=None, apply=False):
    """把钩子加进宿主的 event（已经有就不动）；改之前留一份备份。backed：这次安装已经备份过的文件，同一个文件只备份一次
    （开关和叫醒两个钩子改同一份配置，备份名精确到秒，跨秒时会多出一份）。apply=False 只列要做什么。"""
    from ....synapse.hosts import has_hook, read_json_config, repoint, write
    original, data = read_json_config(path)
    groups = data.setdefault("hooks", {}).setdefault(event, [])
    moved = repoint(groups, SCRIPTS, command)
    groups[:] = [g for g in groups if g.get("hooks") != []]
    there = has_hook([g.get("hooks", []) for g in groups], SCRIPTS, command)
    if there and not moved:
        return None
    if apply:
        if path.exists() and (backed is None or path not in backed):
            shutil.copy2(path, path.with_name(f"{path.name}.bak-observe-switch-{datetime.now():%Y%m%d-%H%M%S}"))
            if backed is not None:
                backed.add(path)
        if not there:
            groups.append({"hooks": [{"type": "command", "command": command, "timeout": 5}]})
        write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", original=original)
    return f"{path}：{event} {'换了' if there else '加了'} {host} 的{'开关' if event == 'UserPromptSubmit' else '叫醒'}钩子"


def _agy_hook(path, command, event="PreInvocation", backed=None, apply=False):
    """把钩子加进 agy 的 ~/.gemini/config/hooks.json（顶层是组名 memory-harness，PreInvocation / Stop 是扁平列表）。"""
    from ....synapse.hosts import has_hook, read_json_config, repoint, write
    original, data = read_json_config(path)
    entries = data.setdefault("memory-harness", {}).setdefault(event, [])
    moved = repoint([entries], SCRIPTS, command)
    there = has_hook([entries], SCRIPTS, command)
    if there and not moved:
        return None
    if apply:
        if path.exists() and (backed is None or path not in backed):
            shutil.copy2(path, path.with_name(f"{path.name}.bak-observe-switch-{datetime.now():%Y%m%d-%H%M%S}"))
            if backed is not None:
                backed.add(path)
        if not there:
            entries.append({"type": "command", "command": command, "timeout": 5})
        write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", original=original)
    return f"{path}：{event} {'换了' if there else '加了'} agy 的{'开关' if event == 'PreInvocation' else '叫醒'}钩子"


def install(home=Path.home(), python=None, apply=False, hosts=("claude", "codex", "agy")):
    """装 Claude Code 命令、codex / agy skill（符号链接到 `mh/skills/`，改仓库即生效）和各宿主的开关钩子、叫醒钩子（Stop）。
    apply=False 只列要做什么；宿主里指向搬家前位置的链接就地换掉。codex 的新钩子要用户在 codex 里信任一次才会运行。
    dsh 的 bundle 要挂进 web profile、重启 dsh web，不在这里做（宿主由用户重启）。返回做了什么。"""
    done = []
    where = {"claude": ".claude/settings.json", "codex": ".codex/hooks.json", "agy": ".gemini/config/hooks.json"}
    for name in NAMES:
        if "claude" in hosts:
            done.append(_link(SKILL / name / "claude" / f"{name}.md", home / ".claude/commands" / f"{name}.md", apply))
        for host, folder in (("codex", ".codex/skills"), ("agy", ".gemini/config/skills")):
            if host in hosts:
                done.append(_link(SKILL / name / "codex" / name, home / folder / name, apply))
    if python is None:
        from ....synapse.hosts import python as host_python
        python = host_python()
    hook, backed = shlex.quote(str(HERE / "hook.py")), set()      # 检出、解释器的路径都可能带空格
    python = shlex.quote(python)
    for host in ("claude", "codex", "agy"):
        if host not in hosts:
            continue
        path, label = home / where[host], {"claude": "Claude Code"}.get(host, host)
        if host == "agy":
            done.append(_agy_hook(path, f"{python} -I -S {hook} agy", "PreInvocation", backed, apply))
            done.append(_agy_hook(path, f"{python} -I -S {hook} agy stop", "Stop", backed, apply))
        else:
            done.append(_hook(path, f"{python} -I -S {hook} {host}", label, backed=backed, apply=apply))
            done.append(_hook(path, f"{python} -I -S {hook} {host} stop", label, "Stop", backed, apply))
    return [x for x in done if x]
