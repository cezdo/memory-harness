"""`mh hosts`：把本机的 Claude Code、Codex、dsh、AGY 接上 mh，一条命令装全（design/synapse/设计.md“宿主接入”）。

    python3 -m mh hosts                      # 看：装着的宿主各缺什么
    python3 -m mh hosts --apply              # 装缺的；改配置前备份，已经好的不动，能重跑
    python3 -m mh hosts claude codex --apply # 只装点名的

每个宿主要的几样：手记和联想的钩子、MCP、开关命令（observe、联想）、内核态、两个 skill。各样由所属模块的安装器做，
这里只编排和补上原来靠手改的两处（Claude Code 的钩子和 MCP、dsh 的 profile）。Linux 和 macOS 用同一份：解释器、relay 按平台取。
装完要由用户重启宿主；Codex 的新钩子要在它的 /hooks 里信任一次。别的宿主照 design/synapse/接入.md 接。
"""
import json
import os
import shlex
import shutil
import subprocess
import tomllib
from datetime import datetime
from pathlib import Path

from . import link, mcp_command, ours_server, parse, python, read_json_config, relay, same_command, write

ROOT = Path(__file__).resolve().parents[3]
HOSTS = ("claude", "codex", "dsh", "agy")
SKILLS = ("mh-describe", "mh-zhengming")
DSH_PLUGINS = {"mh-synapse": "mh/synapse/hosts/dsh", "mh-observe-switch": "mh/engram/observe/switch/dsh"}
DSH_MOVED = {"mh-synapse": ("mh/synapse/dsh",)}      # 插件搬家前在仓库里的位置
# 各宿主换配置目录的环境变量：设成别处时这里不猜，让用户自己指
HOME_ENV = {"claude": ("CLAUDE_CONFIG_DIR", ".claude"), "codex": ("CODEX_HOME", ".codex"), "dsh": ("DSH_HOME", ".dsh")}


class Step:
    """一件要做的事：说明，和 --apply 时做它的函数（None：只能由人做）。"""

    def __init__(self, what, do=None):
        self.what, self.do = what, do


def present(host, home):
    """这台机器上有没有这个宿主：命令在 PATH 上，或者配置目录在。"""
    # ~/.gemini 单有目录不算：Gemini CLI 也用它
    where = {"claude": [".claude"], "codex": [".codex"], "dsh": [".dsh/profiles"],
             "agy": [".gemini/config", ".gemini/antigravity", ".gemini/antigravity-cli", ".gemini/antigravity-acp"]}
    return bool(shutil.which(host)) or any((home / p).exists() for p in where[host])


def _read_json(path):
    return read_json_config(path, allow_blank=True)[1]


def _backup(path):
    if path.exists():
        shutil.copy2(path, path.with_name(f"{path.name}.bak-hosts-{datetime.now():%Y%m%d-%H%M%S-%f}"))


def _write_json(path, data, original):
    _backup(path)
    write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", original=original)


def _commands(groups):
    return [h.get("command", "") for g in groups for h in g.get("hooks", [])]


def _link(src, dst):
    try:
        what = link(src, dst, False)
    except FileExistsError as e:
        return [Step(str(e))]
    return [Step(f"链接 {what}", lambda: link(src, dst, True))] if what else []


def _module_installers(host, home):
    """开关命令和钩子、内核态：各模块自己的安装器，按宿主点名。"""
    from ...engram import elevate
    from ...engram.observe import switch as observe_switch
    from ..push import switch as souhatsu_switch
    out = []
    for module, takes_python in ((observe_switch, True), (souhatsu_switch, False), (elevate, True)):
        kw = {"home": home, "hosts": (host,), **({"python": python()} if takes_python else {})}
        try:
            todo = module.install(apply=False, **kw)
        except (FileExistsError, ValueError) as e:
            out.append(Step(str(e)))
            continue
        if todo:
            out.append(Step("；".join(todo), lambda module=module, kw=kw: module.install(apply=True, **kw)))
    return out


# ---- Claude Code ----

def claude_hook(module, hook):
    """Claude Code 的钩子命令：装了 relay（服务机）就经它连常驻服务。"""
    r = relay()
    via = [str(r), "--hook", hook, "--"] if r else []
    return f"cd {shlex.quote(str(ROOT))} && " + shlex.join([*via, python(), "-m", *module.split()])


def _cli_env(home):
    """调宿主命令时的环境：配置落在指定的家目录里，换配置目录的变量不带过去。"""
    dropped = {name for name, _ in HOME_ENV.values()}
    return dict({k: v for k, v in os.environ.items() if k not in dropped}, HOME=str(home))


def _claude_mcp(home, cli, add, old):
    """`claude mcp add` 不覆盖同名项，要先删：加不上就把原来那项写回去；用户在项里加的环境变量和别的键保留。"""
    path, env = home / ".claude.json", _cli_env(home)
    _backup(path)

    if _read_json(path).get("mcpServers", {}).get("mh") != old:
        raise ValueError(f"{path} 的 mh 项在安装期间已变，请重跑")

    def put(entry, expected):
        original, data = read_json_config(path, allow_blank=True)
        if data.get("mcpServers", {}).get("mh") != expected:
            raise ValueError(f"{path} 的 mh 项在安装期间已变，请重跑")
        data.setdefault("mcpServers", {})["mh"] = entry
        write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", original=original)
    if old:
        subprocess.run([cli, "mcp", "remove", "--scope", "user", "mh"], check=True, env=env)
    try:
        subprocess.run([cli, *add[1:]], check=True, env=env)
    except (OSError, subprocess.CalledProcessError):
        if old:
            put(old, None)
        raise
    if old:
        new = _read_json(path).get("mcpServers", {}).get("mh", {})
        merged = {**old, **new, "env": {**old.get("env", {}), **new.get("env", {})}}
        if merged != new:
            put(merged, new)


def _claude_groups(groups, mine, command, extra):
    """一个事件的钩子组改成接好的样子。本仓库装的钩子就地换命令（现行的原样留着），组上的 matcher、钩子上的超时等不动；
    触发条件和其余字段都一样的重复项收成一条；一条都没有才添。别的钩子原样。"""
    out, seen, found = [], [], False
    for group in groups:
        kept = []
        for h in group.get("hooks", []):
            if mine(h.get("command", "")):
                found = True
                if not same_command(h["command"], command):
                    h = dict(h, command=command)
                same = ({k: v for k, v in group.items() if k != "hooks"}, {k: v for k, v in h.items() if k != "command"})
                if same in seen:
                    continue
                seen.append(same)
            kept.append(h)
        if kept or not group.get("hooks"):
            out.append(dict(group, hooks=kept) if "hooks" in group else group)
    if not found:
        out.append({"hooks": [{"type": "command", "command": command, **extra}]})
    return out


def claude(home):
    out = []
    settings = home / ".claude/settings.json"
    want = (("SessionStart", "mh inject", "inject", {}),
            ("UserPromptSubmit", "mh.synapse.push.associate", "associate", {"timeout": 30}))
    for event, module, hook, extra in want:
        def mine(command, args=tuple(module.split())):
            p = parse(command)
            return bool(p) and p.args == args
        groups = _read_json(settings).get("hooks", {}).get(event, [])
        fixed = _claude_groups(groups, mine, claude_hook(module, hook), extra)
        if fixed == groups:
            continue

        def do(event=event, mine=mine, module=module, hook=hook, extra=extra):
            original, data = read_json_config(settings, allow_blank=True)
            hooks = data.setdefault("hooks", {})
            hooks[event] = _claude_groups(hooks.get(event, []), mine, claude_hook(module, hook), extra)
            _write_json(settings, data, original)
        out.append(Step(f"{settings}：{event} {'换' if any(mine(c) for c in _commands(groups)) else '加'} {hook} 钩子", do))
    cmd = mcp_command(["env", f"PYTHONPATH={ROOT}", python(), "-m", "mh.synapse.pull.mcp"])
    server = _read_json(home / ".claude.json").get("mcpServers", {}).get("mh")
    words = [server.get("command", ""), *server.get("args", [])] if server else []
    if server and not ours_server(server):
        out.append(Step(f"{home / '.claude.json'}：叫 mh 的是别的 MCP，保留着没动；要接 mh，把它改个名后重跑"))
    elif not same_command(words, cmd):
        cli = shutil.which("claude")
        add = ["claude", "mcp", "add", "--scope", "user", "mh", "--", *cmd]
        if cli:
            def do(cli=cli, add=add, old=server):
                _claude_mcp(home, cli, add, old)
            out.append(Step("MCP：" + shlex.join(add), do))
        else:
            out.append(Step("PATH 上没有 claude，装好后执行：" + shlex.join(add)))
    if _read_json(settings).get("disableAllHooks"):
        out.append(Step(f"{settings} 里 disableAllHooks 开着：手记、联想不会送达（按你的设置没动）"))
    for name in SKILLS:
        out += _link(ROOT / "mh/skills" / name, home / ".claude/skills" / name)
    return out + _module_installers("claude", home)


# ---- Codex ----

def codex(home):
    from .codex import install as ci
    target = home / ".codex"
    out = []
    hooks = _read_json(target / "hooks.json").get("hooks", {})
    hooks_stale = ci.updated_hooks(hooks) != hooks
    config = target / "config.toml"
    text, parsed = ci.load(config)
    server = parsed.get("mcp_servers", {}).get("mh", {})
    words = [server.get("command", ""), *server.get("args", [])]
    mcp_stale = (not same_command(words, ci.server_command()) or server.get("env", {}).get("PYTHONPATH") != str(ROOT)
                 or server.get("env", {}).get("MH_HOST") != "codex" or "default_tools_approval_mode" not in server)
    if mcp_stale:
        try:
            ci.rewrite(text or "")
        except ValueError as e:
            why = f"{e}；" if ours_server(server) else ""
            out.append(Step(f"{config}：{why}{ci.manual(server)}"))
            mcp_stale = False
    if hooks_stale or mcp_stale:
        what = "、".join(n for n, on in (("钩子", hooks_stale), ("MCP", mcp_stale)) if on)
        trust = "（装完在 Codex 的 /hooks 里信任一次）" if hooks_stale else ""
        out.append(Step(f"{target}：写 mh 的{'' if hooks_stale else ' '}{what}{trust}",
                        lambda hooks_=hooks_stale, mcp=mcp_stale: ci.install(target, hooks_=hooks_, mcp=mcp)))
    if server.get("enabled") is False:
        out.append(Step(f"{config}：mh 的 MCP 停用着（enabled = false），按你的设置没动"))
    if parsed.get("features", {}).get("hooks") is False:
        out.append(Step(f"{config}：钩子关着（features.hooks = false），手记、联想不会送达（按你的设置没动）"))
    for name in SKILLS:
        out += _link(ROOT / "mh/skills" / name, target / "skills" / name)
    return out + _module_installers("codex", home)


# ---- AGY ----

def agy(home):
    from .agy import install as ai
    target = home / ".gemini/config"
    group = _read_json(target / "hooks.json").get(ai.GROUP, {})
    stale = False
    for event, entries in ai.configuration()[ai.GROUP].items():
        have = group.get(event, [])
        if "matcher" in entries[0]:
            have = [(g.get("matcher"), c) for g in have for c in _commands([g]) if ai.ours(c)]
            want = [(g["matcher"], c) for g in entries for c in _commands([g])]
        else:
            have = [h.get("command", "") for h in have if ai.ours(h.get("command", ""))]
            want = [h["command"] for h in entries]
        stale |= sorted(have) != sorted(want)
    server = _read_json(target / "mcp_config.json").get("mcpServers", {}).get("mh", {})
    wanted, mine = ai.mcp_server(), ours_server(server)
    if mine:
        stale |= any(server.get(k) != wanted[k] for k in ("command", "args"))
        stale |= any(server.get("env", {}).get(k) != v for k, v in wanted["env"].items())
    out = [Step(f"{target}：写 mh 的钩子{'和 MCP' if mine else ''}", lambda: ai.install(target, skills=False))] if stale else []
    if not mine:
        out.append(Step(f"{target / 'mcp_config.json'}：叫 mh 的是别的 MCP，保留着没动；要接 mh，把它改个名后重跑"))
    if server.get("disabled"):
        out.append(Step(f"{target / 'mcp_config.json'}：mh 的 MCP 停用着（disabled），按你的设置没动"))
    for n in ai.SKILLS:
        out += _link(ROOT / "mh/skills" / n, target / "skills" / n)
    return out + _module_installers("agy", home)


# ---- dsh ----

def dsh_profile(home, name=None):
    """装进哪个 profile：点名的；否则 web，没有 web 而有 desktop 就装 desktop。"""
    if name and (name in (".", "..") or Path(name).name != name):
        raise ValueError(f"profile 名不是 profiles 下的一个目录名：{name}")
    base = home / ".dsh/profiles"
    for n in ([name] if name else ["web", "desktop"]):
        if (base / n / "package.json").exists():
            return base / n
    return None


def _dsh_plugins(profile):
    """一个 profile 里两个插件的步骤：登记在 package.json，node_modules 里链接到本仓库。"""
    package = profile / "package.json"
    data = _read_json(package)
    bundles = data.get("dsh", {}).get("profile", {}).get("bundles", [])
    deps = data.get("dependencies", {})
    want = {n: f"link:{ROOT / rel}" for n, rel in DSH_PLUGINS.items()}
    modules = {n: profile / "node_modules" / n for n in want}
    ok = all(deps.get(n) == spec and n in bundles and modules[n].resolve() == (ROOT / DSH_PLUGINS[n]).resolve()
             for n, spec in want.items())
    # 同名但不是本仓库插件的东西先拦下：不能换掉，也不能改了一半才停
    foreign = []
    for n, rel in DSH_PLUGINS.items():
        places = (rel, *DSH_MOVED.get(n, ()))
        try:
            link(ROOT / rel, modules[n], False, moved=places)
        except FileExistsError as e:
            foreign.append(str(e))
        spec = deps.get(n)
        if spec and not (spec.startswith("link:") and spec.rstrip("/").endswith(tuple("/" + p for p in places))):
            foreign.append(f"{package} 里的依赖 {n} 指向 {spec}，不是本仓库的插件")
    if foreign:
        return [Step("；".join(foreign) + "（这个 profile 的插件没装）")]
    if ok:
        return []

    def do():
        original, fresh = read_json_config(package, allow_blank=True)
        for n, spec in want.items():
            current = fresh.get("dependencies", {}).get(n)
            if current != deps.get(n) and current != spec:
                raise ValueError(f"{package} 里的 {n} 在安装期间已变，请重跑")
        for n, path in modules.items():        # 链接先做：建不成就还没登记
            link(ROOT / DSH_PLUGINS[n], path, True, moved=DSH_MOVED.get(n, ()))
        fresh.setdefault("dependencies", {}).update(want)
        listed = fresh.setdefault("dsh", {}).setdefault("profile", {}).setdefault("bundles", [])
        listed += [n for n in want if n not in listed]
        _write_json(package, fresh, original)
    return [Step(f"{package}：挂 {'、'.join(want)}（链接到本仓库；装完重启 dsh）", do)]


def dsh(home, name=None):
    profile = dsh_profile(home, name)
    out = _dsh_plugins(profile) if profile else []
    others = []      # 不点名时，别的装过本插件的 profile 一起更新（搬家后不用逐个点名）
    for package in sorted((home / ".dsh/profiles").glob("*/package.json") if not name else []):
        if package.parent == profile:
            continue
        try:
            if "mh-synapse" in _read_json(package).get("dependencies", {}):
                others.append(package.parent)
                out += _dsh_plugins(package.parent)
        except (OSError, ValueError, AttributeError, RuntimeError) as e:
            out.append(Step(f"{package} 读不了：{e}"))
    if not profile and not others:
        return out + [Step(f"{home / '.dsh/profiles'} 里没有 {name or 'web 或 desktop'} profile：先起一次 dsh（dsh web）再跑")]
    for n in SKILLS:
        out += _link(ROOT / "mh/skills" / n, home / ".dsh/skills" / n)
    return out


# ---- 编排 ----

def plan(host, home=None, profile=None):
    home = Path(home or Path.home())
    env = HOME_ENV.get(host)
    # CLAUDE_CONFIG_DIR 设了（哪怕就是缺省目录）.claude.json 的位置也跟着变，同样不猜
    if env and home == Path.home() and os.environ.get(env[0]) and (
            host == "claude" or Path(os.environ[env[0]]).expanduser() != home / env[1]):
        return [Step(f"环境变量 {env[0]} 指向别处（{os.environ[env[0]]}）：这里只装默认位置 ~/{env[1]}，去掉它再跑，或照接入手册手动装")]
    try:
        return dsh(home, profile) if host == "dsh" else {"claude": claude, "codex": codex, "agy": agy}[host](home)
    # 一个宿主的配置读不了、结构认不出、链接成环，别的照装
    except (OSError, ValueError, AttributeError, TypeError, KeyError, RuntimeError) as e:
        return [Step(f"配置读不了，修好再跑：{e}")]


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="python3 -m mh hosts", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("hosts", nargs="*", metavar="宿主", help="、".join(HOSTS) + "；不写就是本机装着的")
    ap.add_argument("--apply", action="store_true", help="动手装（改配置前备份）；不带只看")
    ap.add_argument("--dsh-profile", help="dsh 装进哪个 profile（默认 web，没有则 desktop）")
    a = ap.parse_args(argv)
    bad = [h for h in a.hosts if h not in HOSTS]
    if bad:
        ap.error("不认识的宿主：" + "、".join(bad) + "；支持 " + "、".join(HOSTS) + "，别的照 design/synapse/接入.md 接")
    home = Path.home()
    picked = a.hosts or [h for h in HOSTS if present(h, home)]
    if not picked:
        print("本机没认出支持的宿主：" + "、".join(HOSTS))
        return 0
    failed = 0
    for host in picked:
        steps = plan(host, home, a.dsh_profile)
        print(f"== {host}" + ("：都装好了" if not steps else ""))
        for s in steps:
            print(f"  [{'缺' if s.do else '人'}] {s.what}")
            if a.apply and s.do:
                try:
                    s.do()
                except Exception as e:        # 一步出错记下，后面的照做
                    failed += 1
                    print(f"      没装成：{e}")
    if not a.apply:
        print("（预览；加 --apply 才动手）")
    else:
        left = {h: plan(h, home, a.dsh_profile) for h in picked}
        left = {h: v for h, v in left.items() if v}
        print("装完再看：" + ("都好了" if not left else "还缺 " + "、".join(f"{h} {len(v)} 项" for h, v in left.items())))
        print("重启宿主后生效；Codex 在 /hooks 里信任新钩子。")
        return 1 if failed or left else 0
    return 0
