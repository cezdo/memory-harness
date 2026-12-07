"""生成 agy 配置；--apply 时备份并安装到 ~/.gemini/config。"""

import argparse
import json
from datetime import datetime
from pathlib import Path
import shlex
import shutil
from .. import link, mcp_command, ours_server, parse, python, read_json_config, write

ROOT = Path(__file__).resolve().parents[4]
PREFIX = f"env PYTHONPATH={shlex.quote(str(ROOT))} {shlex.quote(python())} -m mh.synapse.hosts.agy "
def ours(command):
    p = parse(command)
    return bool(p) and len(p.args) == 2 and p.args[0] == "mh.synapse.hosts.agy"
GROUP = "memory-harness"
SKILLS = ("mh-zhengming", "mh-describe")
# CLI 里 mh 的工具叫 mcp_mh_<工具>，懒加载时是 call_mcp_tool；ACP 交给钩子的是裸工具名（server_name 另给，钩子看不到；2026-11-20）
BIND_MATCHER = "^mcp__?mh_.*|^call_mcp_tool$|^(evoke|relive|roam|yorimichi|shiori)$"


def configuration():
    def flat(action):
        return {"type": "command", "command": PREFIX + action, "timeout": 30}

    def grouped(action, matcher):
        return {"matcher": matcher, "hooks": [{"type": "command", "command": PREFIX + action, "timeout": 5}]}

    return {
        GROUP: {
            "SessionStart": [flat("start")],
            "PreInvocation": [flat("associate")],
            "PreToolUse": [grouped("bind", BIND_MATCHER)],
        }
    }


def mcp_server():
    # MH_HOST 写进 MCP 的环境：经 relay 连常驻服务时，服务不经过 hosts.agy 的 mcp 入口，靠它认宿主
    cmd = mcp_command([python(), "-m", "mh.synapse.hosts.agy", "mcp"])
    return {
        "command": cmd[0],
        "args": cmd[1:],
        "env": {"PYTHONPATH": str(ROOT), "MH_HOST": "agy"},
    }


def install(home=Path.home() / ".gemini/config", skills=True):
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    hooks_path = home / "hooks.json"
    mcp_path = home / "mcp_config.json"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    for old in (hooks_path, mcp_path):
        if old.exists():
            shutil.copy2(old, old.with_name(old.name + ".bak-synapse-" + stamp))

    original, current = read_json_config(hooks_path, allow_blank=True)
    group = current.setdefault(GROUP, {})
    for event, entries in configuration()[GROUP].items():
        if event in ("PreToolUse", "PostToolUse"):
            keep = []
            for g in group.get(event, []):
                hs = [h for h in g.get("hooks", []) if not ours(h.get("command", ""))]
                if hs:
                    keep.append(dict(g, hooks=hs))
            group[event] = keep + entries
        else:
            keep = [h for h in group.get(event, []) if not ours(h.get("command", ""))]
            group[event] = keep + entries
    write(hooks_path, json.dumps(current, ensure_ascii=False, indent=2) + "\n", original=original)

    original, mcp = read_json_config(mcp_path, allow_blank=True)
    servers, new = mcp.setdefault("mcpServers", {}), mcp_server()
    old = servers.get("mh", {})
    if ours_server(old):      # 叫 mh 的是用户自己的 MCP 就不动
        # 用户在 mh 项里加的东西（停用开关、别的环境变量）保留
        servers["mh"] = {**old, **new, "env": {**old.get("env", {}), **new["env"]}}
        write(mcp_path, json.dumps(mcp, ensure_ascii=False, indent=2) + "\n", original=original)

    for name in SKILLS if skills else ():
        link(ROOT / "mh/skills" / name, home / "skills" / name, True)
    print(f"已安装到 {home}。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.apply:
        install()
    else:
        print(json.dumps(configuration(), ensure_ascii=False, indent=2))
