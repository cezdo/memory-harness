"""生成配置；--apply 时备份并安装到当前 CODEX_HOME（默认 ~/.codex）。"""

import argparse
import copy
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import tomllib
from .. import mcp_command, ours_server, parse, python, write
from datetime import datetime

ROOT = Path(__file__).resolve().parents[4]
PREFIX = f"env PYTHONPATH={shlex.quote(str(ROOT))} {shlex.quote(python())} -m mh.synapse.hosts.codex "
def ours(command):
    """这条钩子是不是本适配器装的（E2 之前的模块名是 mh.synapse.codex）。"""
    p = parse(command)
    return bool(p) and len(p.args) == 2 and p.args[0] in ("mh.synapse.codex", "mh.synapse.hosts.codex")


def configuration():
    def group(action, **extra):
        handler = {"type": "command", "command": PREFIX + action,
                   "timeout": 30 if action in ("start", "associate") else 5}
        if action in ("start", "associate"):
            handler["additionalContextLimit"] = 5000
        return dict(hooks=[handler], **extra)

    # 宿主事件的影子（event）2026-10-19 关了，不装（design/synapse/设计.md“hosts”）
    return {"hooks": {"SessionStart": [group("start")], "UserPromptSubmit": [group("associate")],
                      "PreToolUse": [group("bind", matcher="^mcp__mh__")]}}      # 所有 mh 工具都要会话号（10-30：yorimichi 漏了）


def server_command():
    return mcp_command([python(), "-m", "mh.synapse.hosts.codex", "mcp"])


def wanted():
    """mh 项里本适配器管的字段：命令、参数、环境变量。"""
    cmd = server_command()
    # MH_HOST 写进 MCP 的环境：经 relay 连常驻服务时，服务不经过 hosts.codex 的 mcp 入口，靠它认宿主（X10）
    return cmd[0], cmd[1:], {"PYTHONPATH": str(ROOT), "MH_HOST": "codex"}


def _value(v):
    return json.dumps(v, ensure_ascii=False)          # 这里只写字符串和字符串数组，JSON 的写法就是 TOML


def _body(text, table):
    """独占一行的 [table] 表头下面那段的起止位置；没有给 None。"""
    head = re.search(rf"(?m)^[ \t]*\[{re.escape(table)}\][ \t]*(?:#.*)?$\n?", text)
    if not head:
        return None
    after = re.search(r"(?m)^[ \t]*\[", text[head.end():])
    return head.end(), head.end() + after.start() if after else len(text)


def _put(text, table, values):
    """把 values 写进 [table]：有这个键就换那一处，没有就加在表头下；没有这张表就在末尾添一张。"""
    span = _body(text, table)
    if span is None:
        block = f"[{table}]\n" + "".join(f"{k} = {_value(v)}\n" for k, v in values.items())
        return (text.rstrip("\n") + "\n\n" if text.strip() else "") + block
    body = text[span[0]:span[1]]
    for k, v in values.items():
        line = f"{k} = {_value(v)}\n"
        pattern = rf"(?ms)^[ \t]*{k}[ \t]*=[ \t]*(?:\[.*?\]|[^\n]*?)[ \t]*(?:#[^\n]*)?(?:\n|\Z)"
        body, n = re.subn(pattern, lambda _: line, body, count=1)
        if not n:
            body = line + body
    return text[:span[0]] + body + text[span[1]:]


def load(config):
    """config.toml 的原文（不转换换行）和解析结果；没有这个文件是空的。"""
    text = config.read_bytes().decode() if config.exists() else ""
    return text, tomllib.loads(text.removeprefix("\ufeff"))


def manual(server):
    """没法替用户改时给的手动改法（值按 TOML 写）。"""
    if server and not ours_server(server):
        return "叫 mh 的是别的 MCP，保留着没动；要接 mh，把它改个名后重跑"
    command, args, env = wanted()
    pairs = "、".join(f"{k} = {_value(v)}" for k, v in env.items())
    return (f"MCP 没动，手动改 mh 这一项：command = {_value(command)}，args = {_value(args)}，"
            f"没有 default_tools_approval_mode 就加 default_tools_approval_mode = \"approve\"；"
            f"它的 env 里加上或改成 {pairs}，别的变量留着")


def rewrite(text):
    """config.toml 改成接好 mh 的样子：只动 mh 项里本适配器管的字段（审批方式缺了才补），别处一个字不碰。
    改完重新解析，和“原来的内容只换这几个字段”对不上（写法认不出、叫 mh 的是别的 MCP）就抛 ValueError，什么都不写。"""
    bom, text = ("\ufeff", text[1:]) if text.startswith("\ufeff") else ("", text)
    newline = "\r\n" if "\r\n" in text else "\n"
    text = text.replace("\r\n", "\n")
    old = tomllib.loads(text)
    command, args, env = wanted()
    expect = copy.deepcopy(old)
    try:
        mine = expect.setdefault("mcp_servers", {}).setdefault("mh", {})
        if not ours_server(mine):
            raise ValueError("叫 mh 的是别的 MCP")
        approval = {} if "default_tools_approval_mode" in mine else {"default_tools_approval_mode": "approve"}
        mine.update(command=command, args=args, **approval)
        mine.setdefault("env", {}).update(env)
    except (AttributeError, TypeError):
        raise ValueError("mcp_servers 的结构认不出") from None
    new = _put(_put(text, "mcp_servers.mh", {"command": command, "args": args, **approval}), "mcp_servers.mh.env", env)
    try:
        same = tomllib.loads(new) == expect
    except tomllib.TOMLDecodeError:
        same = False
    if not same:
        raise ValueError("mh 项的写法认不出，没法只改它的字段")
    return bom + new.replace("\n", newline)


def install(home, hooks_=True, mcp=True):
    home.mkdir(parents=True, exist_ok=True)
    path, config = home / "hooks.json", home / "config.toml"
    todo = []
    if mcp:
        todo.append((config, rewrite(load(config)[0])))      # 认不出就在写任何东西之前停下
    if hooks_:
        current = json.loads(path.read_text()) if path.exists() else {}
        hooks = current.setdefault("hooks", {})
        for event, groups in configuration()["hooks"].items():
            # 只更新本适配器拥有的 handler，保留用户的其他 hooks。
            keep = []
            for group in hooks.get(event, []):
                handlers = [h for h in group.get("hooks", [])
                            if not ours(h.get("command", ""))]
                if handlers:
                    keep.append(dict(group, hooks=handlers))
            hooks[event] = keep + groups
        todo.append((path, json.dumps(current, ensure_ascii=False, indent=2) + "\n"))
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    for old, text in todo:
        if old.exists():
            shutil.copy2(old, old.with_name(old.name + ".bak-synapse-" + stamp))
        write(old, text)
    print(f"已安装到 {home}；在 Codex /hooks 中审阅并信任 Synapse hooks。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.apply:
        install(Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")))
    else:
        print(json.dumps(configuration(), ensure_ascii=False, indent=2))
