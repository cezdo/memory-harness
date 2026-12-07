"""`mh hosts` 的测试：空家目录里装四个宿主，再看一遍应当没有可做的；用户原有的配置保留。claude 用照着写配置的假命令
（Codex 的配置由安装器自己改，不调 codex）。

python3 -m unittest mh.synapse.hosts.setup_test
"""
import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from .. import hosts
from . import setup
from ...engram import elevate
from ...engram.observe import switch as observe_switch

CLAUDE = """#!{py}
import json, os, pathlib, sys
p = pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR") or os.environ["HOME"]) / ".claude.json"
d = json.loads(p.read_text()) if p.exists() else {{}}
a = sys.argv[1:]
if a[:2] == ["mcp", "add"] and os.environ.get("FAIL_CLAUDE_ADD"):
    sys.exit(1)
if a[:2] == ["mcp", "add"]:
    cmd = a[a.index("--") + 1:]
    d.setdefault("mcpServers", {{}})[a[a.index("--") - 1]] = {{"type": "stdio", "command": cmd[0], "args": cmd[1:], "env": {{}}}}
elif a[:2] == ["mcp", "remove"]:
    d["mcpServers"].pop(a[-1])
p.write_text(json.dumps(d))
"""

class Setup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home, bin_ = self.root / "home", self.root / "bin"
        self.home.mkdir()
        bin_.mkdir()
        for name, body in (("claude", CLAUDE), ("codex", "#!{py}\n")):
            (bin_ / name).write_text(body.format(py=sys.executable))
            (bin_ / name).chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "DSH_HOME")}
        p = patch.dict(os.environ, dict(env, HOME=str(self.home), PATH=f"{bin_}{os.pathsep}{env.get('PATH', '')}"), clear=True)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        profile = self.home / ".dsh/profiles/web"
        profile.mkdir(parents=True)
        (profile / "package.json").write_text(json.dumps(
            {"dsh": {"profile": {"bundles": ["@x/base"]}}, "dependencies": {"other": "1"}}))
        settings = self.home / ".claude/settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"theme": "dark", "hooks": {"SessionStart": [
            {"hooks": [{"type": "command", "command": "my-own-hook"}]},
            {"hooks": [{"type": "command", "command": "cd /old/checkout && python3 -m mh inject"}]}]}}))

    def run_main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = setup.main(list(argv))
        return code, out.getvalue()

    def test_preview_changes_nothing(self):
        before = sorted((str(p), p.stat().st_mtime_ns) for p in self.home.rglob("*"))
        code, out = self.run_main(*setup.HOSTS)
        self.assertEqual(code, 0)
        self.assertIn("预览", out)
        self.assertEqual(sorted((str(p), p.stat().st_mtime_ns) for p in self.home.rglob("*")), before)

    def test_apply_then_nothing_left(self):
        self.codex_config("model = 'kept'\n")
        code, out = self.run_main(*setup.HOSTS, "--apply")
        self.assertEqual(code, 0, out)
        self.assertIn("装完再看：都好了", out)
        for host in setup.HOSTS:
            self.assertEqual([s.what for s in setup.plan(host, self.home)], [], host)
        settings = json.loads((self.home / ".claude/settings.json").read_text())
        self.assertEqual(settings["theme"], "dark")
        commands = [h["command"] for g in settings["hooks"]["SessionStart"] for h in g["hooks"]]
        self.assertIn("my-own-hook", commands)                                  # 别的钩子留着
        self.assertEqual(len([c for c in commands if "mh inject" in c]), 1)     # 旧检出的换掉
        self.assertNotIn("/old/checkout", " ".join(commands))
        every = " ".join(h["command"] for gs in settings["hooks"].values() for g in gs for h in g["hooks"])
        for part in ("mh.synapse.push.associate", "observe/switch/hook.py", "elevate/hook.py"):
            self.assertIn(part, every)
        self.assertIn("mh.synapse.pull.mcp", json.loads((self.home / ".claude.json").read_text())["mcpServers"]["mh"]["args"])
        codex = tomllib.loads((self.home / ".codex/config.toml").read_text())
        self.assertEqual((codex["model"], codex["mcp_servers"]["mh"]["env"]["MH_HOST"]), ("kept", "codex"))
        package = json.loads((self.home / ".dsh/profiles/web/package.json").read_text())
        self.assertEqual(package["dsh"]["profile"]["bundles"], ["@x/base", "mh-synapse", "mh-observe-switch"])
        self.assertEqual(package["dependencies"]["other"], "1")
        self.assertTrue((self.home / ".dsh/profiles/web/node_modules/mh-synapse/index.js").is_file())
        self.assertEqual(json.loads((self.home / ".gemini/config/mcp_config.json").read_text())
                         ["mcpServers"]["mh"]["env"]["MH_HOST"], "agy")
        for folder in (".claude/skills", ".codex/skills", ".dsh/skills", ".gemini/config/skills"):
            self.assertTrue((self.home / folder / "mh-describe/SKILL.md").is_file(), folder)

    def test_only_named_host_is_touched(self):
        self.run_main("claude", "--apply")
        self.assertFalse((self.home / ".codex").exists())
        self.assertFalse((self.home / ".gemini").exists())

    def test_foreign_file_is_left_alone(self):
        target = self.home / ".claude/skills/mh-describe"
        target.mkdir(parents=True)
        steps = setup.plan("claude", self.home)
        self.assertTrue(any(s.do is None and "先看清" in s.what for s in steps))
        self.run_main("claude", "--apply")
        self.assertFalse(target.is_symlink())

    def test_desktop_profile_and_relay(self):
        web = self.home / ".dsh/profiles/web"
        web.rename(web.with_name("desktop"))
        self.assertEqual(setup.dsh_profile(self.home).name, "desktop")
        with patch.object(setup, "relay", return_value=Path("/tools/relay/mh-relay")):
            self.assertIn("/tools/relay/mh-relay --hook inject -- ", setup.claude_hook("mh inject", "inject"))

    def json_at(self, rel):
        return json.loads((self.home / rel).read_text())

    def hook_commands(self, rel):
        return [h["command"] for gs in self.json_at(rel)["hooks"].values() for g in gs for h in g["hooks"]]

    def test_user_settings_in_mh_entries_survive(self):
        config = self.home / ".codex/config.toml"
        config.parent.mkdir()
        config.write_text('[mcp_servers.mh]\ncommand = "/gone/python3"\nargs = ["-m", "mh.synapse.old"]\ndisabled_tools = ["shiori"]\nenabled = false\n'
                          'default_tools_approval_mode = "prompt"\n\n[mcp_servers.mh.env]\nMH_MCP_READONLY = "1"\n')
        agy = self.home / ".gemini/config/mcp_config.json"
        agy.parent.mkdir(parents=True)
        agy.write_text(json.dumps({"mcpServers": {"mh": {"command": "/gone/python3", "args": ["-m", "mh.synapse.old"],
                                                         "disabled": True, "env": {"MH_MCP_READONLY": "1"}}}}))
        (self.home / ".claude.json").write_text(json.dumps(
            {"mcpServers": {"mh": {"command": "/gone/python3", "args": ["-m", "mh.synapse.old"], "env": {"MH_MCP_READONLY": "1"}}}}))
        code, out = self.run_main("claude", "codex", "agy", "--apply")
        self.assertEqual(code, 1, out)                 # 停用的项按原样留着，算没装全
        self.assertIn("enabled = false", out)
        self.assertIn("disabled", out)
        server = tomllib.loads(config.read_text())["mcp_servers"]["mh"]
        self.assertEqual((server["disabled_tools"], server["enabled"], server["default_tools_approval_mode"],
                          server["env"]["MH_MCP_READONLY"]), (["shiori"], False, "prompt", "1"))
        server = json.loads(agy.read_text())["mcpServers"]["mh"]
        self.assertEqual((server["disabled"], server["env"]["MH_MCP_READONLY"], server["env"]["MH_HOST"]),
                         (True, "1", "agy"))
        server = self.json_at(".claude.json")["mcpServers"]["mh"]
        self.assertEqual(server["env"]["MH_MCP_READONLY"], "1")
        self.assertIn("mh.synapse.pull.mcp", server["args"])

    def test_failed_claude_add_keeps_old_entry(self):
        old = {"command": "/gone/python3", "args": ["-m", "mh.synapse.old"], "env": {}}
        (self.home / ".claude.json").write_text(json.dumps({"mcpServers": {"mh": old}}))
        with patch.dict(os.environ, {"FAIL_CLAUDE_ADD": "1"}):
            code, out = self.run_main("claude", "--apply")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.json_at(".claude.json")["mcpServers"]["mh"], old)

    def test_moved_checkout_is_relinked(self):
        self.run_main(*setup.HOSTS, "--apply")
        here, old = str(setup.ROOT), "/gone/checkout"
        for p in self.home.rglob("*"):            # 装好的东西全改成指向一个已经不在的检出
            if p.is_symlink():
                target = os.readlink(p)
                p.unlink()
                p.symlink_to(target.replace(here, old))
            elif p.is_file() and p.suffix in (".json", ".toml") and ".bak" not in p.name:
                p.write_text(p.read_text().replace(here, old))
        code, out = self.run_main(*setup.HOSTS, "--apply")
        self.assertEqual(code, 0, out)
        for p in self.home.rglob("*"):
            if p.is_symlink():
                self.assertTrue(p.exists(), p)
            elif p.is_file() and p.suffix in (".json", ".toml") and ".bak" not in p.name:
                self.assertNotIn(old, p.read_text(), p)

    def test_checkout_path_with_spaces(self):
        for module in (observe_switch, elevate):
            spaced = Path("/new checkout") / module.HERE.relative_to(setup.ROOT)
            with patch.object(module, "HERE", spaced), patch.object(module, "SKILL", module.SKILL):
                for _ in range(2):                    # 第二遍不再重复加
                    module.install(home=self.home, apply=True, hosts=("claude",))
                self.assertEqual(module.install(home=self.home, apply=False, hosts=("claude",)), [])
                script = str(spaced / "hook.py")
                ours = [c for c in self.hook_commands(".claude/settings.json") if script in c]
                self.assertTrue(ours)
                for c in ours:
                    self.assertIn(script, shlex.split(c))

    def test_relay_installed_or_removed_is_noticed(self):
        hosts_ = ("claude", "codex", "agy")
        self.run_main(*hosts_, "--apply")
        tool = self.root / "tools/relay/mh-relay"
        tool.parent.mkdir(parents=True)
        tool.write_text("#!/bin/sh\n")
        tool.chmod(0o755)
        with patch.object(setup, "relay", return_value=tool), patch.object(hosts, "relay", return_value=tool):
            self.assertTrue(all(setup.plan(h, self.home) for h in hosts_))
            self.run_main(*hosts_, "--apply")
            self.assertEqual([h for h in hosts_ if setup.plan(h, self.home)], [])
        tool.unlink()
        self.assertTrue(all(setup.plan(h, self.home) for h in hosts_))       # relay 没了

    def test_one_broken_host_does_not_stop_the_rest(self):
        broken = self.home / ".codex/config.toml"
        broken.parent.mkdir()
        broken.write_text("[mcp_servers.mh\n")
        solid = self.home / ".dsh/profiles/web/node_modules/mh-observe-switch"
        solid.mkdir(parents=True)
        package = self.home / ".dsh/profiles/web/package.json"
        before = package.read_text()
        code, out = self.run_main(*setup.HOSTS, "--apply")
        self.assertEqual(code, 1, out)
        self.assertEqual(package.read_text(), before)
        self.assertEqual(setup.plan("agy", self.home), [])

    def codex_config(self, text):
        path = self.home / ".codex/config.toml"
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
        return path

    def test_codex_edits_only_its_fields(self):
        text = ('# 用户的注释\nmodel = "kept"\n[mcp_servers.mh]  # 行尾注释\ncommand = "/gone/python3"\nargs = [\n  "-m",\n  "mh.synapse.old",  # a]b\n]\n'
                'enabled = false\ndisabled_tools = ["shiori"]\nwhen = 2026-12-01T00:00:00Z\n"键 🙂" = {{ "内" = 1 }}\n'
                '[mcp_servers.mh.env]\nMH_MCP_READONLY = "1"\nPYTHONPATH = "/old"\n[mcp_servers.other]\nunknown = 1\n')
        text = text.replace("{{", "{").replace("}}", "}")
        before = tomllib.loads(text)
        path = self.codex_config(text)
        self.run_main("codex", "--apply")
        after = tomllib.loads(path.read_text())
        mine, old = after["mcp_servers"].pop("mh"), before["mcp_servers"].pop("mh")
        self.assertEqual(after, before)                                   # 别处一个字段不动
        env, old_env = mine.pop("env"), old.pop("env")
        self.assertEqual({k: v for k, v in env.items() if k in old_env and k != "PYTHONPATH"}, {"MH_MCP_READONLY": "1"})
        for key in ("command", "args", "default_tools_approval_mode"):
            mine.pop(key), old.pop(key, None)
        self.assertEqual(mine, old)                                       # 停用、工具限制、日期、自定义键都在
        self.assertIn("# 用户的注释", path.read_text())
        self.assertEqual([s.what for s in setup.plan("codex", self.home) if s.do], [])

    def test_codex_unfamiliar_forms_are_left_to_user(self):
        old = 'command = "/gone/python3", args = ["-m", "mh.synapse.old"]'
        lines = old.replace(", args", "\nargs")
        for text in (f'[mcp_servers."mh"]\n{lines}\nenabled = false\n',
                     f'mcp_servers = {{ mh = {{ {old}, enabled = false }} }}\n',
                     f'[mcp_servers]\nmh = {{ {old} }}\n',
                     f'[mcp_servers.mh]\n{lines}\nenv = {{ KEY = "v" }}\n'):
            path = self.codex_config(text)
            code, out = self.run_main("codex", "--apply")
            self.assertEqual((code, path.read_text()), (1, text), text)
            for part in ("MCP 没动", 'command = "', 'default_tools_approval_mode = "approve"', 'MH_HOST = "codex"'):
                self.assertIn(part, out)
            self.assertTrue((self.home / ".codex/hooks.json").exists())    # 钩子照装

    def test_codex_preserves_field_comments_and_literal_hashes(self):
        path = self.codex_config('[mcp_servers.mh]\n  command = "/old/#dir/python3"  # launcher\n'
                                 'args = [  # arguments\n  "-m", "mh.synapse.old",  # module ]\n]  # end\n'
                                 '[mcp_servers.mh.env]\nPYTHONPATH = """a#b\nc#d"""\t# checkout\n')
        code, out = self.run_main("codex", "--apply")
        self.assertEqual(code, 0, out)
        text = path.read_text()
        for comment in ("  # launcher", "# arguments", "# module ]", "  # end", "\t# checkout"):
            self.assertEqual(text.count(comment), 1)
        self.assertNotIn("#dir", text)
        self.assertNotIn("#d", text)
        self.assertEqual(self.run_main("codex", "--apply")[0], 0)
        self.assertEqual(path.read_text(), text)

    def test_codex_upgrade_keeps_custom_hook_conditions(self):
        from .codex import install as ci
        hooks = ci.configuration()["hooks"]
        group = hooks["SessionStart"][0]
        group["matcher"] = "resume"
        group["hooks"][0].update(command="python3 -m mh.synapse.codex start", timeout=60)
        hooks["Stop"] = [{"hooks": [{"command": "python3 -m mh.synapse.codex event"}]}]
        target = self.home / ".codex"
        target.mkdir(exist_ok=True)
        path = target / "hooks.json"
        path.write_text(json.dumps({"hooks": hooks}))
        ci.install(target, mcp=False)
        updated = json.loads(path.read_text())["hooks"]
        self.assertEqual(updated["SessionStart"][0]["matcher"], "resume")
        self.assertEqual(updated["SessionStart"][0]["hooks"][0]["timeout"], 60)
        self.assertEqual(ci.updated_hooks(updated), updated)

    def test_codex_removes_only_retired_event_handlers(self):
        self.assertEqual(self.run_main("codex", "--apply")[0], 0)
        path = self.home / ".codex/hooks.json"
        data = json.loads(path.read_text())
        old = {"type": "command", "command": "env PYTHONPATH=/old /usr/bin/python3 -m mh.synapse.codex event"}
        other = dict(old, command="echo mh.synapse.codex event")
        events = ("PostToolUse", "Stop", "SubagentStop", "PostCompact")
        for event in events:
            data["hooks"].setdefault(event, []).append({"matcher": "x", "hooks": [old, other]})
        path.write_text(json.dumps(data))
        code, out = self.run_main("codex", "--apply")
        self.assertEqual(code, 0, out)
        groups = json.loads(path.read_text())["hooks"]
        for event in events:
            self.assertEqual(groups[event], data["hooks"][event][:-1] + [{"matcher": "x", "hooks": [other]}])
        before = path.read_bytes()
        self.assertEqual(self.run_main("codex", "--apply")[0], 0)
        self.assertEqual(path.read_bytes(), before)

    def test_codex_detects_edit_between_read_and_replace(self):
        path = self.codex_config('[mcp_servers.mh]\ncommand = "/old/python3"\nargs = ["-m", "mh.synapse.old"]\n')
        edited = path.read_text() + '[editor]\nsaved = true\n'
        copy = shutil.copy2
        def save_after_backup(src, dst):
            result = copy(src, dst)
            if src == path:
                path.write_text(edited)
            return result
        with patch.object(shutil, "copy2", side_effect=save_after_backup):
            code, out = self.run_main("codex", "--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("在安装期间已变", out)
        self.assertEqual(path.read_text(), edited)
        self.assertEqual(self.run_main("codex", "--apply")[0], 0)
        self.assertTrue(tomllib.loads(path.read_text())["editor"]["saved"])

    def test_concurrent_writers_keep_one_complete_update(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        path = self.home / "shared"
        gate = Barrier(2)
        def save(value):
            original = hosts.read_config(path)
            gate.wait(timeout=5)
            try:
                hosts.write(path, value, original=original)
            except ValueError:
                return None
            return value
        with ThreadPoolExecutor(2) as pool:
            written = list(pool.map(save, ("first", "second")))
        self.assertEqual(written.count(None), 1)
        self.assertIn(path.read_text(), written)

    def test_other_servers_named_mh_are_kept(self):
        codex = self.codex_config('[mcp_servers.mh]\nurl = "https://example.org/mcp"\n')
        claude = self.home / ".claude.json"
        agy = self.home / ".gemini/config/mcp_config.json"
        agy.parent.mkdir(parents=True)
        for entry in ({"type": "http", "url": "https://example.org/mcp"}, {"serverUrl": "https://example.org/mcp"},
                      {"command": "my-own-server", "args": []},
                      {"command": "ssh", "args": ["box", "python3", "-m", "mh.synapse.pull.mcp"]},
                      {"command": "env", "args": ["MH_MCP_READONLY=1", "/usr/bin/python3", "-m", "mh.synapse.pull.mcp"]},
                      {"command": "/usr/local/bin/audit", "args": ["/usr/bin/python3", "-m", "mh.synapse.pull.mcp"]}):
            claude.write_text(json.dumps({"mcpServers": {"mh": entry}}))
            agy.write_text(json.dumps({"mcpServers": {"mh": entry}}))
            code, out = self.run_main("claude", "codex", "agy", "--apply")
            self.assertEqual(code, 1, out)
            self.assertEqual(out.count("别的 MCP，保留着没动"), 3, out)
            self.assertEqual(self.json_at(".claude.json")["mcpServers"]["mh"], entry)
            self.assertEqual(json.loads(agy.read_text())["mcpServers"]["mh"], entry)
            self.assertEqual(codex.read_text(), '[mcp_servers.mh]\nurl = "https://example.org/mcp"\n')
            self.assertIn("memory-harness", self.json_at(".gemini/config/hooks.json"))

    def test_codex_keeps_bom_and_newlines(self):
        path = self.codex_config("")
        path.write_bytes('\ufeffmodel = "kept"\r\n'.encode())
        code, out = self.run_main("codex", "--apply")
        self.assertEqual(code, 0, out)
        data = path.read_bytes()
        self.assertTrue(data.startswith("\ufeff".encode()))
        self.assertEqual(data.count(b"\n"), data.count(b"\r\n"))

    def test_wrong_arguments_and_retired_python_are_noticed(self):
        self.run_main("claude", "codex", "agy", "--apply")
        server = self.json_at(".claude.json")
        server["mcpServers"]["mh"]["args"].remove("-m")
        (self.home / ".claude.json").write_text(json.dumps(server))
        config = self.home / ".codex/config.toml"
        config.write_text(config.read_text().replace(', "mcp"]', "]"))
        self.assertTrue(setup.plan("claude", self.home))
        self.assertTrue(setup.plan("codex", self.home))
        self.run_main("claude", "codex", "--apply")
        files = (".claude/settings.json", ".codex/hooks.json", ".gemini/config/hooks.json")
        for rel in files:                       # 开关、内核钩子的解释器没了
            path = self.home / rel
            path.write_text(path.read_text().replace(f"{hosts.python()} -I -S", "/gone/python3 -I -S"))
        for host in ("claude", "codex", "agy"):
            self.assertTrue(setup.plan(host, self.home), host)
        code, out = self.run_main("claude", "codex", "agy", "--apply")
        self.assertEqual(code, 0, out)
        for rel in files:
            self.assertNotIn("/gone/", (self.home / rel).read_text())

    def test_real_checkouts_with_odd_names(self):
        """拷一份真检出到带引号、空格的路径里装两遍，再改成它的前缀名重跑。"""
        first, second = self.root / "O'Brien mh-a10", self.root / "O'Brien mh"
        shutil.copytree(setup.ROOT / "mh", first / "mh", ignore=shutil.ignore_patterns("__pycache__", "target"))

        def apply(root):
            p = subprocess.run([sys.executable, "-B", "-m", "mh", "hosts", *setup.HOSTS, "--apply"],
                               cwd=root, capture_output=True, text=True, env=dict(os.environ, PYTHONPATH=str(root)))
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            return p.stdout

        def commands():
            out = {}
            for rel in (".claude/settings.json", ".codex/hooks.json"):
                for event, groups in self.json_at(rel)["hooks"].items():
                    out[rel, event] = [h["command"] for g in groups for h in g["hooks"]]
            for event, entries in self.json_at(".gemini/config/hooks.json")["memory-harness"].items():
                out["agy", event] = [h["command"] for g in entries for h in g.get("hooks", [g])]
            return out
        apply(first)
        once = commands()
        self.assertNotIn("[缺]", apply(first))
        self.assertEqual(commands(), once)
        self.assertTrue(once[".codex/hooks.json", "SessionStart"])
        first.rename(second)
        apply(second)
        moved = commands()
        self.assertEqual({k: len(v) for k, v in moved.items()}, {k: len(v) for k, v in once.items()})
        for key, values in moved.items():
            for c in values:
                self.assertNotIn("mh-a10", c, key)
        self.assertNotIn("[缺]", apply(second))

    def test_only_named_dsh_profile_installed(self):
        web = self.home / ".dsh/profiles/web"
        web.rename(web.with_name("headless"))
        self.run_main("dsh", "--dsh-profile", "headless", "--apply")
        code, out = self.run_main("dsh", "--apply")
        self.assertEqual(code, 0, out)

    def test_user_hooks_and_links_that_mention_mh_stay(self):
        mine = ["audit.sh 'python -m mh inject'", "wrap /usr/bin/python3 -I -S /old/mh/engram/elevate/hook.py claude prompt",
                "python3 -I -S record_hook.py /old/mh/engram/elevate/hook.py claude prompt",
                "python3 -I -S /x/record.py /old/mh/engram/elevate/hook.py claude prompt",
                "echo python3 -m mh.synapse.push.associate"]
        settings = self.home / ".claude/settings.json"
        settings.write_text(json.dumps({"hooks": {e: [{"hooks": [{"type": "command", "command": c} for c in mine]}]
                                                  for e in ("SessionStart", "UserPromptSubmit")}}))
        codex_mine = "wrap python3 -m mh.synapse.hosts.codex start --log"
        (self.home / ".codex").mkdir()
        (self.home / ".codex/hooks.json").write_text(json.dumps(
            {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": codex_mine}]}]}}))
        plugin = self.home / "my-plugin"
        plugin.mkdir()
        dsh = self.home / ".dsh/profiles/web/node_modules/mh-synapse"
        dsh.parent.mkdir()
        dsh.symlink_to(plugin)
        skill = self.home / ".codex/skills/no-observe"
        skill.parent.mkdir()
        skill.symlink_to("/r/mh/engram/observe/switch/codex/custom-skill")
        self.run_main(*setup.HOSTS, "--apply")
        for c in mine:
            self.assertEqual(self.hook_commands(".claude/settings.json").count(c), 2, c)
        self.assertIn(codex_mine, self.hook_commands(".codex/hooks.json"))
        self.assertEqual(os.readlink(dsh), str(plugin))
        self.assertEqual(os.readlink(skill), "/r/mh/engram/observe/switch/codex/custom-skill")

    def test_command_that_cannot_start_is_noticed(self):
        self.run_main("claude", "codex", "--apply")
        config, server = self.home / ".codex/config.toml", self.home / ".claude.json"
        config.write_text(config.read_text().replace(f'"{hosts.python()}"', '"/gone/python3"'))   # 装了 relay 时解释器在 args 里
        server.write_text(server.read_text().replace(hosts.python(), "/gone/python3"))
        self.assertTrue(setup.plan("claude", self.home))
        self.assertTrue(setup.plan("codex", self.home))
        code, out = self.run_main("claude", "codex", "--apply")
        self.assertEqual(code, 0, out)

    def test_dsh_profiles(self):
        web = self.home / ".dsh/profiles/web"
        other = web.with_name("headless")
        other.mkdir()
        (other / "package.json").write_text("{}")
        self.run_main("dsh", "--apply")
        self.run_main("dsh", "--dsh-profile", "headless", "--apply")
        link = other / "node_modules/mh-synapse"
        link.unlink()
        link.symlink_to("/gone/checkout/mh/synapse/hosts/dsh")
        (other / "package.json").write_text((other / "package.json").read_text().replace(str(setup.ROOT), "/gone/checkout"))
        code, out = self.run_main("dsh", "--apply")                       # 不点名也一起更新
        self.assertEqual(code, 0, out)
        self.assertNotIn("/gone/checkout", (other / "package.json").read_text())
        self.assertTrue(link.exists())
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "package.json").write_text("{}")
        for name in (str(outside), "../../../outside", ".."):
            code, _ = self.run_main("dsh", "--dsh-profile", name, "--apply")
            self.assertEqual((code, (outside / "package.json").read_text()), (1, "{}"), name)

    def test_odd_structure_and_failed_link(self):
        (self.home / ".claude/settings.json").write_text('{"hooks": []}')
        blocked = self.home / ".dsh/profiles/web/node_modules"
        blocked.write_text("不是目录")
        package = self.home / ".dsh/profiles/web/package.json"
        before = package.read_text()
        code, out = self.run_main(*setup.HOSTS, "--apply")
        self.assertEqual(code, 1, out)
        self.assertEqual(package.read_text(), before)
        self.assertEqual(setup.plan("agy", self.home), [])

    def test_commands_written_without_quotes_are_replaced(self):
        """公开 a10 的开关、内核钩子不给路径加引号：带空格、引号的检出装完跑不起来，重跑要换掉、不装两份。"""
        for name in ("My Projects", "O'Brien", "R&D", "OneDrive - Acme", "a;b $HOME (1)"):
            for module in (observe_switch, elevate):
                shutil.rmtree(self.home / ".claude", ignore_errors=True)
                shutil.rmtree(self.home / ".codex", ignore_errors=True)
                spaced = self.root / name / module.HERE.relative_to(setup.ROOT)
                with patch.object(module, "HERE", spaced), patch.object(module, "SKILL", module.SKILL):
                    module.install(home=self.home, apply=True, hosts=("claude", "codex"), python=hosts.python())
                    for rel in (".claude/settings.json", ".codex/hooks.json"):
                        path = self.home / rel
                        data = json.loads(path.read_text())
                        for groups in data["hooks"].values():
                            for g in groups:
                                for h in g["hooks"]:
                                    if h["command"] != "my-own-hook":
                                        h["command"] = " ".join(shlex.split(h["command"]))      # 退回不加引号的写法
                        path.write_text(json.dumps(data))
                    count = len(self.hook_commands(".codex/hooks.json"))
                    module.install(home=self.home, apply=True, hosts=("claude", "codex"), python=hosts.python())
                    for rel in (".claude/settings.json", ".codex/hooks.json"):
                        commands = self.hook_commands(rel)
                        for c in commands:
                            self.assertIn(str(spaced / "hook.py"), shlex.split(c), c)
                    self.assertEqual(len(self.hook_commands(".codex/hooks.json")), count)

    def test_interpreter_path_with_spaces(self):
        fake = self.root / "My Tools/bin/python3"
        fake.parent.mkdir(parents=True)
        fake.symlink_to(sys.executable)
        from .agy import install as ai
        from .codex import install as ci
        prefix = lambda module: f"env PYTHONPATH={shlex.quote(str(setup.ROOT))} {shlex.quote(str(fake))} -m {module} "
        with patch.object(hosts, "python", return_value=str(fake)), patch.object(setup, "python", return_value=str(fake)), \
                patch.object(ci, "python", return_value=str(fake)), patch.object(ai, "python", return_value=str(fake)), \
                patch.object(ci, "PREFIX", prefix("mh.synapse.hosts.codex")), patch.object(ai, "PREFIX", prefix("mh.synapse.hosts.agy")):
            for _ in range(2):
                code, out = self.run_main("claude", "codex", "agy", "--apply")
                self.assertEqual(code, 0, out)
        agy = [h["command"] for es in self.json_at(".gemini/config/hooks.json")["memory-harness"].values()
               for e in es for h in e.get("hooks", [e])]
        for commands in (self.hook_commands(".claude/settings.json"), self.hook_commands(".codex/hooks.json"), agy):
            self.assertEqual(len(commands), len(set(commands)), commands)
            for c in [c for c in commands if c != "my-own-hook"]:
                self.assertIn(str(fake), shlex.split(c), c)

    def test_claude_hooks_keep_their_conditions(self):
        settings = self.home / ".claude/settings.json"
        ours = f"cd {setup.ROOT} && python3 -m mh inject"
        group = lambda matcher, **kw: {"matcher": matcher, "hooks": [{"type": "command", "command": ours, **kw}]}
        settings.write_text(json.dumps({"hooks": {"SessionStart": [
            group("startup", timeout=12), group("resume"), group("resume"), {"matcher": "clear", "hooks": [
                {"type": "command", "command": "my-own-hook"}]}]}}))
        code, out = self.run_main("claude", "--apply")
        self.assertEqual(code, 0, out)
        got = [(g.get("matcher"), [(h["command"], h.get("timeout")) for h in g["hooks"]])
               for g in self.json_at(".claude/settings.json")["hooks"]["SessionStart"]]
        new = setup.claude_hook("mh inject", "inject")
        self.assertEqual(got, [("startup", [(new, 12)]), ("resume", [(new, None)]), ("clear", [("my-own-hook", None)])])

    def test_grouped_kernel_hooks_keep_conditions_order_and_timeouts(self):
        path = self.home / ".claude/settings.json"
        cmd = f'/usr/bin/python3 -I -S "{elevate.HERE}/hook.py" claude pre'
        def guard(timeout):
            return {"type": "command", "command": cmd, "timeout": timeout}
        other = {"type": "command", "command": "custom"}
        data = {"hooks": {"PreToolUse": [
            {"matcher": "Edit", "hooks": [guard(5), other, guard(12)]},
            {"matcher": "Write", "hooks": [guard(12)]},
            {"matcher": "Edit", "hooks": [guard(5)]}]}}
        path.write_text(json.dumps(data))
        self.assertEqual(self.run_main("claude", "--apply")[0], 0)
        groups = json.loads(path.read_text())["hooks"]["PreToolUse"]
        self.assertEqual([(g["matcher"], [h.get("timeout") for h in g["hooks"]]) for g in groups],
                         [("Edit", [5, None, 12]), ("Write", [12])])
        self.assertEqual(groups[0]["hooks"][1], other)
        before = path.read_bytes()
        self.assertEqual(self.run_main("claude", "--apply")[0], 0)
        self.assertEqual(path.read_bytes(), before)

    def test_launcher_with_own_source_name_is_kept(self):
        entry = {"command": "env", "args": ["MH_HOST=laptop", "/usr/bin/python3", "-m", "mh.synapse.pull.mcp"]}
        (self.home / ".claude.json").write_text(json.dumps({"mcpServers": {"mh": entry}}))
        code, out = self.run_main("claude", "--apply")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.json_at(".claude.json")["mcpServers"]["mh"], entry)


if __name__ == "__main__":
    unittest.main()
