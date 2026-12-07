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
from .. import mcp_command, ours_server, parse, python, read_config, read_json_config, write
from datetime import datetime

ROOT = Path(__file__).resolve().parents[4]
PREFIX = f"env PYTHONPATH={shlex.quote(str(ROOT))} {shlex.quote(python())} -m mh.synapse.hosts.codex "
def ours(command):
    """这条钩子是不是本适配器装的（之前的模块名是 mh.synapse.codex）。"""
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


def without_retired(hooks):
    """早期安装器还在这四个事件上装过 event；同组的其他命令和用户的事件保留。"""
    result = dict(hooks)
    for name in ("PostToolUse", "Stop", "SubagentStop", "PostCompact"):
        groups = []
        for group in hooks.get(name, []):
            handlers = group.get("hooks", [])
            keep = []
            for h in handlers:
                parsed = parse(h.get("command", ""))
                if not parsed or parsed.args not in (("mh.synapse.codex", "event"), ("mh.synapse.hosts.codex", "event")):
                    keep.append(h)
            if keep == handlers:
                groups.append(group)
            elif keep:
                groups.append(dict(group, hooks=keep))
        if groups != hooks.get(name, []):
            if groups:
                result[name] = groups
            else:
                del result[name]
    return result


def updated_hooks(hooks):
    """原地升级属于 mh 的命令，沿用每一组的条件和用户设置的 handler 字段。"""
    result = without_retired(hooks)
    for event, defaults in configuration()["hooks"].items():
        default = defaults[0]["hooks"][0]
        expected = parse(default["command"]).args[-1]
        groups, seen = [], []
        for group in result.get(event, []):
            condition = {k: v for k, v in group.items() if k != "hooks"}
            handlers = []
            for handler in group.get("hooks", []):
                old = handler.get("command", "")
                if ours(old):
                    if parse(old).args[-1] != expected:
                        continue
                    handler = {**default, **handler, "command": default["command"]}
                    if (condition, handler) in seen:
                        continue
                    seen.append((condition, handler))
                handlers.append(handler)
            if handlers or not group.get("hooks"):
                groups.append(dict(group, hooks=handlers) if "hooks" in group else group)
        result[event] = groups if seen else groups + defaults
    return result


def server_command():
    return mcp_command([python(), "-m", "mh.synapse.hosts.codex", "mcp"])


def wanted():
    """mh 项里本适配器管的字段：命令、参数、环境变量。"""
    cmd = server_command()
    # MH_HOST 写进 MCP 的环境：经 relay 连常驻服务时，服务不经过 hosts.codex 的 mcp 入口，靠它认宿主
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


_INCOMPLETE = object()


def _parsed_value(text):
    try:
        return tomllib.loads("v = " + text)["v"]
    except tomllib.TOMLDecodeError:
        return _INCOMPLETE


def _put_field(body, key, value):
    line = re.search(rf"(?m)^[ \t]*{key}[ \t]*=[ \t]*", body)
    if not line:
        return f"{key} = {_value(value)}\n" + body
    start = line.end()
    for end in re.compile(r"\n|\Z").finditer(body, start):
        raw = body[start:end.start()]
        old = _parsed_value(raw)
        if old is not _INCOMPLETE:
            break
    else:
        raise ValueError(f"{key} 的写法认不出")
    if old == value:
        return body

    # 省掉 # 到行尾仍解析为同一个值，才是注释。引号和多行字符串里的 # 都由 TOML 自己辨认。
    notes = []
    tail = raw[len(raw.rstrip(" \t")):]
    pos = 0
    for row in raw.split("\n"):
        stop = pos + len(row)
        for mark in re.finditer("#", row):
            if _parsed_value(raw[:pos + mark.start()] + raw[stop:]) == old:
                if stop == len(raw):
                    prefix = row[:mark.start()]
                    tail = prefix[len(prefix.rstrip(" \t")):] + row[mark.start():]
                else:
                    notes.append(row[:len(row) - len(row.lstrip(" \t"))] + row[mark.start():] + "\n")
                break
        pos = stop + 1
    return body[:line.start()] + "".join(notes) + line.group() + _value(value) + tail + body[end.start():]


def _put(text, table, values):
    """只改 mh 表里点名的值；旧数组内部的注释贴在该字段上方。"""
    span = _body(text, table)
    if span is None:
        block = f"[{table}]\n" + "".join(f"{k} = {_value(v)}\n" for k, v in values.items())
        if text and not text.endswith("\n"):
            text += "\n"
        if text and not text.endswith("\n\n"):
            text += "\n"
        return text + block
    body = text[span[0]:span[1]]
    for key, value in values.items():
        body = _put_field(body, key, value)
    head = text[:span[0]]
    if head and not head.endswith("\n"):
        head += "\n"
    return head + body + text[span[1]:]


def load(config):
    """读一次配置，同时取得原文和解析结果。"""
    text = read_config(config) or ""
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
        original = read_config(config)
        todo.append((config, original, rewrite(original or "")))      # 认不出就在写任何东西之前停下
    if hooks_:
        original, current = read_json_config(path)
        current["hooks"] = updated_hooks(current.get("hooks", {}))
        todo.append((path, original, json.dumps(current, ensure_ascii=False, indent=2) + "\n"))
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    for old, original, text in todo:
        if old.exists():
            shutil.copy2(old, old.with_name(old.name + ".bak-synapse-" + stamp))
        write(old, text, original=original)
    print(f"已安装到 {home}；在 Codex /hooks 中审阅并信任 Synapse hooks。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.apply:
        install(Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")))
    else:
        print(json.dumps(configuration(), ensure_ascii=False, indent=2))
