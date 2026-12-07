import io
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from . import migrate


def machine(root, *, extra=()):
    """临时目录里搭一台机器：家目录、数据目录（一个小库和几样文件）、实例配置、一处宿主原文。"""
    home = Path(root) / "home"
    data = home / ".local/share/memory-harness"
    config = home / ".config/memory-harness"
    for d in (data / "events", data / "claude-home", data / "assoc-cache-engram", config, home / ".claude/projects/p"):
        d.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(data / "engram.db")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t(x)")
    conn.executemany("INSERT INTO t VALUES(?)", [(i,) for i in range(5)])
    conn.commit()
    conn.close()
    (data / "events/2026-10-10.jsonl").write_text("{}\n")
    (data / "claude-home/.credentials.json").write_text("secret")
    (data / "assoc-cache-engram/x").write_text("cache")
    (data / "observe.lock").write_text("")
    for name in extra:
        (data / name).write_text("?")
    (config / "instance.toml").write_text(f'projects = "~/proj"\n[tools]\ncodex = "{home}/bin/codex"\nother = "/nowhere/x"\n')
    (config / "instance.toml.bak-1").write_text("old")
    (config / "forward.toml").write_text("client")
    (config / "a.key").write_text("k")
    (home / ".claude/projects/p/s.jsonl").write_text("{}\n")
    return home, data, config


class Migrate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def kw(self, home, data, config):
        return dict(home=home, data=data, config=config, roots=[home / ".claude/projects", home / ".codex/sessions"],
                    log=io.StringIO())

    def test_missing_nested_original_stops_before_writing(self):
        old = machine(self.root / "old")
        bundle = self.root / "bundle"
        migrate.export(bundle, **self.kw(*old))
        (bundle / "home/.claude/projects/p/s.jsonl").unlink()
        new = self.root / "new"
        with self.assertRaisesRegex(SystemExit, "s.jsonl"):
            migrate.import_(bundle, data=new / "data", home=new, config=new / "config", force=True, log=io.StringIO())
        self.assertFalse(new.exists())

    def test_custom_instance_moves_only_the_selected_file(self):
        from unittest.mock import patch
        from ..engram.store import instance
        home, data, _ = machine(self.root / "old")
        cfg = home / "sample.toml"
        cfg.write_text('projects="/example/missing"')
        (home / "unrelated.txt").write_text("fixture")
        bundle = self.root / "bundle"
        with patch.object(instance, "PATH", cfg):
            m = migrate.export(bundle, home=home, data=data, roots=[], log=io.StringIO())
        self.assertEqual(m["config"], ["instance.toml"])
        self.assertEqual(dict(m["absolute_paths"])["projects"], "/example/missing")
        new = self.root / "new"
        with patch.object(instance, "PATH", new / "different.toml"):
            migrate.import_(bundle, home=new, data=new / "data", log=io.StringIO())
        self.assertEqual((new / "different.toml").read_bytes(), cfg.read_bytes())

    def test_classify(self):
        self.assertEqual(migrate.classify("engram.db"), "take")
        self.assertEqual(migrate.classify("engram.db-wal"), "stay")       # 快照里已含 WAL
        self.assertEqual(migrate.classify("codex-self-home"), "stay")
        self.assertEqual(migrate.classify("assoc-cache-engram"), "rebuild")
        self.assertIsNone(migrate.classify("new-thing.json"))

    def test_classify_follows_writer(self):
        """写它的服务不搬就留下；点名跟着搬才带走。"""
        self.assertEqual(migrate.classify("reply-log.jsonl"), "stay")
        self.assertEqual(migrate.classify("self-runs"), "stay")
        self.assertEqual(migrate.classify("tidy-state.json"), "take")
        self.assertEqual(migrate.classify("self-runs", (*migrate.LOOPS, "self")), "take")
        self.assertEqual(migrate.classify("tend", (*migrate.LOOPS, "self")), "stay")

    def test_round_trip(self):
        old = machine(self.root / "old", extra=["holds-unregistered.jsonl"])
        bundle = self.root / "bundle"
        m = migrate.export(bundle, **self.kw(*old))
        self.assertIn("holds-unregistered.jsonl", m["plan"]["stay"])
        self.assertFalse((bundle / "data/holds-unregistered.jsonl").exists())
        self.assertEqual(migrate.classify("holds-unregistered.jsonl", (*migrate.LOOPS, "hold")), "take")
        self.assertEqual(m["counts"], {"t": 5})
        self.assertEqual(m["originals"], [".claude/projects"])           # 不存在的来源目录跳过
        self.assertEqual(sorted(m["config"]), ["a.key", "instance.toml"])  # 备份、客户端的 forward.toml 不带
        self.assertFalse((bundle / "data/claude-home").exists())         # 隔离 home 留在原机
        self.assertFalse((bundle / "data/assoc-cache-engram").exists())  # 缓存重建
        self.assertIn(("tools.codex", f"{old[0]}/bin/codex"), [tuple(x) for x in m["absolute_paths"]])

        new = (self.root / "new/home", self.root / "new/home/.local/share/memory-harness", self.root / "new/home/.config/memory-harness")
        log = io.StringIO()
        migrate.import_(bundle, home=new[0], data=new[1], config=new[2], log=log)
        self.assertEqual(migrate.counts(new[1] / "engram.db"), {"t": 5})
        self.assertEqual((new[0] / ".claude/projects/p/s.jsonl").read_text(), "{}\n")
        self.assertTrue((new[2] / "instance.toml").exists())
        self.assertIn("旧机器家目录下", log.getvalue())                     # codex 指在旧家目录
        self.assertIn("tools.other = /nowhere/x", log.getvalue())

        with self.assertRaises(SystemExit):                              # 再导一次：目标已有库
            migrate.import_(bundle, home=new[0], data=new[1], config=new[2], log=io.StringIO())
        migrate.import_(bundle, home=new[0], data=new[1], config=new[2], force=True, log=io.StringIO())
        self.assertTrue(list(new[1].glob("engram.db.before-import-*")))

    def test_unknown_stops(self):
        old = machine(self.root / "old", extra=["new-thing.json"])
        with self.assertRaises(SystemExit) as e:
            migrate.export(self.root / "bundle", **self.kw(*old))
        self.assertIn("new-thing.json", str(e.exception))

    def test_running_loop_stops(self):
        old = machine(self.root / "old")
        import fcntl
        with open(old[1] / "observe.lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(SystemExit):
                migrate.export(self.root / "b1", **self.kw(*old))
            m = migrate.export(self.root / "b2", live=True, **self.kw(*old))
            self.assertTrue(m["live"])

    def test_wal_content_in_snapshot(self):
        old = machine(self.root / "old")
        keep = sqlite3.connect(old[1] / "engram.db")                     # 开着不关：新写的还在 WAL 里
        keep.execute("INSERT INTO t VALUES(99)")
        keep.commit()
        m = migrate.export(self.root / "bundle", **self.kw(*old))
        keep.close()
        self.assertEqual(m["counts"], {"t": 6})

    def test_conflicting_file_stops(self):
        old = machine(self.root / "old")
        bundle = self.root / "bundle"
        migrate.export(bundle, **self.kw(*old))
        rel = ".claude/projects/p/s.jsonl"
        source = bundle / "home" / rel
        new = self.root / "new/home"
        target = new / rel
        target.parent.mkdir(parents=True)
        target.write_bytes(b"[]\n")      # 和包里一样长，但内容不同
        source_mtime = source.stat().st_mtime_ns
        os.utime(target, ns=(source_mtime, source_mtime))
        self.assertEqual(target.stat().st_size, source.stat().st_size)
        self.assertEqual(target.stat().st_mtime_ns, source_mtime)
        kw = dict(home=new, data=new / "d", config=new / "c", log=io.StringIO())

        with self.assertRaisesRegex(SystemExit, "s.jsonl"):
            migrate.import_(bundle, **kw)
        self.assertEqual(target.read_bytes(), b"[]\n")
        self.assertFalse((new / "d").exists())     # 先查完冲突，不动任何目标
        self.assertFalse(list(target.parent.glob("s.jsonl.before-import-*")))

        from unittest.mock import patch
        with patch.object(migrate, "datetime") as clock:
            clock.now.return_value = datetime(2000, 1, 1)
            migrate.import_(bundle, force=True, **kw)
            self.assertEqual(target.read_bytes(), b"{}\n")
            backup = target.with_name("s.jsonl.before-import-20000101-000000")
            self.assertEqual(backup.read_bytes(), b"[]\n")

            target.write_bytes(b"42\n")
            migrate.import_(bundle, force=True, **kw)
            self.assertEqual(target.read_bytes(), b"{}\n")
            self.assertEqual(backup.read_bytes(), b"[]\n")
            self.assertEqual(target.with_name(backup.name + "-2").read_bytes(), b"42\n")

    def test_identical_files_stay_even_with_different_mtimes(self):
        old = machine(self.root / "old")
        bundle = self.root / "bundle"
        migrate.export(bundle, **self.kw(*old))
        new = self.root / "new/home"
        rel = ".claude/projects/p/s.jsonl"
        files = [(bundle / "config/a.key", new / "c/a.key"), (bundle / "home" / rel, new / rel)]
        before = {}
        for source, target in files:
            target.parent.mkdir(parents=True)
            target.write_bytes(source.read_bytes())
            os.utime(target, (1, 1))
            target.chmod(0o600)
            self.assertNotEqual(target.stat().st_mtime_ns, source.stat().st_mtime_ns)
            before[target] = target.stat()
        kw = dict(home=new, data=new / "d", config=new / "c", log=io.StringIO())

        migrate.import_(bundle, **kw)
        for source, target in files:
            with self.subTest(target=target.name):
                self.assertEqual(target.read_bytes(), source.read_bytes())
                self.assertEqual(target.stat().st_mtime_ns, before[target].st_mtime_ns)
                self.assertEqual(target.stat().st_mode, before[target].st_mode)
                self.assertFalse(list(target.parent.glob(f"{target.name}.before-import-*")))
        self.assertEqual(migrate.counts(new / "d/engram.db"), {"t": 5})
        self.assertTrue((new / "c/instance.toml").is_file())

    def test_linked_targets_are_followed(self):
        """目标机器用软链接把原文目录、配置放在别处：跟过去合并，链接和那边原有的文件都在（公开 PR #4 审查，2026-12-01）。"""
        old = machine(self.root / "old")
        bundle = self.root / "bundle"
        migrate.export(bundle, **self.kw(*old))
        new = self.root / "new/home"
        elsewhere = self.root / "elsewhere"
        (elsewhere / "projects").mkdir(parents=True)
        (elsewhere / "projects/mine.jsonl").write_text("mine")
        (elsewhere / "instance.toml").write_bytes((bundle / "config/instance.toml").read_bytes())
        (new / ".claude").mkdir(parents=True)
        (new / "c").mkdir()
        links = [(new / ".claude/projects", elsewhere / "projects"), (new / "c/instance.toml", elsewhere / "instance.toml")]
        for link, target in links:
            link.symlink_to(target)

        migrate.import_(bundle, home=new, data=new / "d", config=new / "c", log=io.StringIO())
        for link, target in links:
            self.assertEqual(os.readlink(link), str(target))
        self.assertEqual((new / ".claude/projects/p/s.jsonl").read_bytes(), b"{}\n")
        self.assertEqual((new / ".claude/projects/mine.jsonl").read_text(), "mine")
        self.assertFalse(list(self.root.rglob("*.before-import-*")))

    def test_nested_link_conflict_backs_up_link(self):
        old = machine(self.root / "old")
        bundle = self.root / "bundle"
        rel = ".claude/projects/p/s.jsonl"
        (old[0] / rel).unlink()
        (old[0] / rel).symlink_to("source.jsonl")
        migrate.export(bundle, **self.kw(*old))
        new = self.root / "new/home"
        target = new / rel
        target.parent.mkdir(parents=True)
        target.symlink_to("unrelated.jsonl")
        kw = dict(home=new, data=new / "d", config=new / "c", log=io.StringIO())

        with self.assertRaisesRegex(SystemExit, "s.jsonl"):
            migrate.import_(bundle, **kw)
        self.assertEqual(os.readlink(target), "unrelated.jsonl")

        migrate.import_(bundle, force=True, **kw)
        self.assertEqual(os.readlink(target), "source.jsonl")
        backup, = target.parent.glob("s.jsonl.before-import-*")
        self.assertEqual(os.readlink(backup), "unrelated.jsonl")

    def test_real_sources(self):
        """来源模块的目录都在家目录下（数据目录里的随隔离 home 留下）。"""
        home = Path.home()
        for r in migrate.source_roots():
            self.assertTrue(r.is_relative_to(home))

    def test_agy_originals(self):
        """agy 只带 observe 读的三样，令牌、bin/、设置留在原机器；summaries 库按 backup 拷成单文件。"""
        home = self.root / "home"
        roots = migrate.source_roots(home=Path.home(), data=self.root / "d")
        agy = [r for r in roots if ".gemini" in r.parts]
        self.assertTrue(agy)
        self.assertEqual({r.name for r in agy}, {"brain", "conversations", "conversation_summaries.db"})
        src = home / ".gemini/antigravity-cli"
        (src / "brain/x").mkdir(parents=True)
        (src / "brain/x/t.jsonl").write_text("{}\n")
        (src / "antigravity-oauth-token").write_text("secret")
        conn = sqlite3.connect(src / "conversation_summaries.db")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE s(a)")
        conn.execute("INSERT INTO s VALUES (1)")
        conn.commit()
        data, config = self.root / "d", self.root / "c"
        data.mkdir()
        m = migrate.export(self.root / "b", home=home, data=data, config=config,
                           roots=[src / "brain", src / "conversation_summaries.db"], log=io.StringIO())
        conn.close()
        out = self.root / "b/home/.gemini/antigravity-cli"
        self.assertTrue((out / "brain/x/t.jsonl").exists())
        self.assertFalse((out / "antigravity-oauth-token").exists())
        self.assertFalse((out / "conversation_summaries.db-wal").exists())
        self.assertEqual(sqlite3.connect(out / "conversation_summaries.db").execute("SELECT a FROM s").fetchall(), [(1,)])
        self.assertIn(".gemini/antigravity-cli/brain", m["originals"])


class Install(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        from . import install
        self.install = install

    def test_tools(self):
        root = self.root / "tools"
        (root / "typesafe/venv/bin").mkdir(parents=True)
        (root / "typesafe/venv/bin/python").write_text("")
        (root / "lexicon").mkdir()                                     # 空目录不算装好
        steps = {s.name: s for s in self.install.tool_steps(root)}
        self.assertEqual(steps["工具 typesafe"].state, self.install.OK)
        self.assertEqual(steps["工具 lexicon"].state, self.install.HUMAN)   # 要拷数据，没给 --from
        self.assertEqual(steps["工具 ltp"].state, self.install.HUMAN)
        steps = {s.name: s for s in self.install.tool_steps(root, source="oldhost:/usr/local/mh-tools")}
        self.assertEqual(steps["工具 ltp"].state, self.install.TODO)
        self.assertIn("pip 装 torch==", steps["工具 ltp"].detail)

    def test_relay(self):
        """relay：没编、源码比二进制新都是“缺”；没有 cargo 要人装；编好且不旧算好。"""
        from unittest.mock import patch
        source = self.root / "crate"
        source.mkdir()
        manifest = source / "Cargo.toml"
        manifest.touch()
        os.utime(manifest, (2, 2))
        self.enterContext(patch.object(self.install, "RELAY_SRC", source))
        root = self.root / "tools"
        s = self.install.relay_step(root, which=lambda t: "/bin/cargo")
        self.assertEqual(s.state, self.install.TODO)
        out = root / "relay/mh-relay"
        out.parent.mkdir(parents=True)
        out.write_text("")
        os.utime(out, (1, 1))                                          # 比源码旧
        self.assertEqual(self.install.relay_step(root, which=lambda t: "/bin/cargo").state, self.install.TODO)
        os.utime(out, (3, 3))
        self.assertEqual(self.install.relay_step(root, which=lambda t: None).state, self.install.OK)
        out.unlink()
        with patch.object(Path, "home", lambda: self.root):
            self.assertEqual(self.install.relay_step(root, which=lambda t: None).state, self.install.HUMAN)

    def test_tunnel(self):
        """隧道：按 [deploy.tunnel] 拼 ssh；没配就没有这一步。"""
        from . import tunnel
        self.assertIsNone(tunnel.command({}))
        self.assertIsNone(self.install.tunnel_step(cfg={}))
        cmd = tunnel.command({"ssh": "box", "forward": ["127.0.0.1:1:127.0.0.1:2"], "control": "/tmp/cm"})
        self.assertEqual(cmd[0], "/usr/bin/ssh")
        self.assertEqual(cmd[-3:], ["-L", "127.0.0.1:1:127.0.0.1:2", "box"])
        self.assertIn("ControlPath=/tmp/cm", cmd)
        self.assertIn("ControlMaster=yes", cmd)
        self.assertNotIn("ControlMaster=yes", tunnel.command({"ssh": "box"}))

    def test_cli(self):
        from unittest.mock import patch
        self.assertEqual(self.install.cli_step(lambda t: f"/bin/{t}").state, self.install.OK)
        with patch.dict("mh.engram.store.instance.INVOKE", {}, clear=True):
            s = self.install.cli_step(lambda t: None)
            self.assertEqual(s.state, self.install.HUMAN)
        with patch.dict("mh.engram.store.instance.INVOKE", {"forward": "http://laptop:3091"}, clear=True):
            s = self.install.cli_step(lambda t: None)                 # 交给别的机器代跑也算好
            self.assertEqual(s.state, self.install.OK)
            self.assertIn("laptop:3091", s.detail)

    def test_config_and_data(self):
        cfg = self.root / "instance.toml"
        s = self.install.config_steps(cfg)[0]
        self.assertEqual(s.state, self.install.TODO)
        s.do()                                                         # 全新部署：照示例抄一份
        self.assertEqual(self.install.config_steps(cfg)[0].state, self.install.OK)
        cfg.write_text('[tools]\ncodex = "/nowhere/codex"\n[show]\npaths = [{path = "/etc/x"}]\n'
                       '[deploy.clients]\nlaptop = "/home/someone"\n')
        s = self.install.config_steps(cfg)[0]
        self.assertEqual(s.state, self.install.HUMAN)
        self.assertIn("/nowhere/codex", s.detail)
        self.assertNotIn("/etc/x", s.detail)                           # 展示页的说明不算
        self.assertNotIn("/home/someone", s.detail)                   # 客户端的家目录在那台机器上，不是这台的
        db = self.root / "engram.db"
        self.assertEqual(self.install.data_step(db).state, self.install.HUMAN)
        s = self.install.data_step(db, fresh=True)
        s.do()
        self.assertEqual(self.install.data_step(db).state, self.install.OK)

    def test_fresh_apply_replans_dependent_services(self):
        import contextlib
        import io
        from unittest.mock import patch
        ins, events = self.install, []

        def build(_source, _pip_index, services, fresh):
            self.assertTrue(services and fresh)
            db_ready = "data" in events
            def service(name):
                return ins.Step(name, ins.OK if name in events else ins.TODO if db_ready else ins.HUMAN,
                                "fixture", lambda: events.append(name))
            return [ins.Step("数据", ins.OK if db_ready else ins.TODO, "fixture", lambda: events.append("data")),
                    service("服务 fixture"), service("MCP 服务")]

        with patch.object(ins, "server_steps", side_effect=build), contextlib.redirect_stdout(io.StringIO()):
            ins.main(["server", "--fresh", "--services", "--no-verify"])
            self.assertEqual(events, [])
            ins.main(["server", "--fresh", "--services", "--apply", "--no-verify"])
        self.assertEqual(events, ["data", "服务 fixture", "MCP 服务"])

    def test_client_apply_reports_unfinished_steps(self):
        import contextlib
        import io
        from unittest.mock import patch
        from .__main__ import main
        ins = self.install
        args = ["install", "client", "--server", "test-host"]
        applied = []
        todo = ins.Step("宿主", ins.TODO, "fixture", lambda: applied.append(1))
        manual = ins.Step("宿主", ins.HUMAN, "手动处理")
        with patch.object(ins, "client_steps", side_effect=[[todo], [todo], [manual], [todo], []]), contextlib.redirect_stdout(io.StringIO()):
            main(args)
            self.assertEqual(applied, [])
            with self.assertRaises(SystemExit) as failure:
                main([*args, "--apply"])
            self.assertEqual(failure.exception.code, 1)
            main([*args, "--apply"])
        self.assertEqual(applied, [1, 1])

    def test_host_error_does_not_skip_other_steps_or_exit_successfully(self):
        import contextlib
        from unittest.mock import patch
        from ..synapse.hosts import setup
        ins = self.install
        applied = []
        def fail():
            raise OSError("配置已变")
        actions = [setup.Step("first", fail), setup.Step("second", lambda: applied.append(2))]
        with (patch.object(setup, "HOSTS", ("codex",)), patch.object(setup, "present", return_value=True),
              patch.object(setup, "plan", side_effect=[actions, []]),
              patch.object(ins, "client_steps", side_effect=lambda server: ins.host_steps()),
              contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as failure):
            ins.main(["client", "--server", "test-host", "--apply"])
        self.assertEqual(failure.exception.code, 1)
        self.assertEqual(applied, [2])

    def test_test_modules(self):
        mods = self.install.test_modules()
        self.assertIn("mh.deploy.test", mods)
        self.assertIn("mh.rhythm.self.hosts.codex_test", mods)        # *_test.py 也认；挑公开包里也有的

    def test_forward_step_preserves_custom_settings(self):
        import subprocess
        from unittest.mock import patch
        from ..synapse.hosts import forward
        path = self.root / "forward.toml"
        original = 'ssh = "old" # note\nrepo = "alternate checkout"\npython = "/opt/other/python"\nrelay = "/opt/relay"\n'
        path.write_text(original)
        self.assertEqual(self.install.forward_step("old", path=path).state, self.install.OK)
        with patch.object(self.install, "_run", return_value=subprocess.CompletedProcess([], 0, "True", "")) as call:
            self.install.forward_step("new", path=path).do()
        self.assertIn("cd 'alternate checkout' && /opt/other/python", call.call_args.args[0][-1])
        self.assertEqual(path.read_text(), original.replace('"old"', '"new"'))
        self.assertEqual(forward.config(path)["relay"], "/opt/relay")

    def test_loaded_launch_agent_reloads_changed_definition(self):
        from unittest.mock import patch
        from ..rhythm import register
        commands = []
        with patch.object(register, "PLATFORM", "launchd"), patch.object(register, "diff", return_value="changed"), \
             patch.object(register, "state", return_value="active"), patch.object(register, "apply", side_effect=lambda names: commands.append("apply")), \
             patch.object(self.install, "_check", side_effect=lambda args: commands.append(args[1])):
            self.install._start("memory-harness-push")
        self.assertEqual(commands, ["bootout", "apply"])

    def test_forward_step(self):
        path = self.root / "forward.toml"
        s = self.install.forward_step("server", python="/opt/homebrew/bin/python3", path=path)
        self.assertEqual(s.state, self.install.TODO)
        from ..synapse.hosts import forward
        path.write_text(s.detail.split("：", 1)[1].replace("，", "\n") + "\n")
        self.assertEqual(forward.config(path)["ssh"], "server")
        self.assertEqual(self.install.forward_step("server", python="/opt/homebrew/bin/python3", path=path).state, self.install.OK)

    def test_forward_mcp_relay(self):
        from ..synapse.hosts import forward
        cfg = {"ssh": "server", "repo": "memory-harness", "python": "python3", "device": "laptop"}
        # 既不是 MCP 也不是代跑钩子的照旧直接 exec python
        other = forward.command(cfg, ["python3", "-m", "mh", "check"], env={})[-1]
        self.assertNotIn("mh-relay", other)
        # inject / associate 钩子经 --hook 走远端 relay
        inj = forward.command(cfg, ["python3", "-m", "mh", "inject"], env={})[-1]
        self.assertIn("mh-relay", inj)
        self.assertIn("--hook inject", inj)
        assoc = forward.command(cfg, ["python3", "-m", "mh.synapse.push.associate"], env={})[-1]
        self.assertIn("--hook associate", assoc)
        # MCP 入口（agy）自动探测远端 mh-relay，带 MH_HOST=agy 并去掉外层 CLAUDE_CODE_SESSION_ID
        agy = forward.command(cfg, ["python3", "-m", "mh.synapse.hosts.agy", "mcp"],
                              env={"CLAUDE_CODE_SESSION_ID": "outer"})[-1]
        self.assertIn("mh-relay", agy)
        self.assertIn("MH_HOST=agy", agy)
        self.assertNotIn("CLAUDE_CODE_SESSION_ID", agy)
        # 默认 MCP（pull.mcp）保留 CLAUDE_CODE_SESSION_ID，也走 relay
        claude = forward.command(cfg, ["python3", "-m", "mh.synapse.pull.mcp"],
                                 env={"CLAUDE_CODE_SESSION_ID": "s1"})[-1]
        self.assertIn("mh-relay", claude)
        self.assertIn("CLAUDE_CODE_SESSION_ID=s1", claude)


class Entry(unittest.TestCase):
    def test_importing_main_runs_nothing(self):
        """装出来的 `mh` 先 import mh.__main__ 再调 main()：import 本身不能执行命令（原来每条命令跑两遍，2026-12-01）。"""
        import subprocess
        import sys
        repo = Path(__file__).resolve().parents[2]
        r = subprocess.run([sys.executable, "-c", "import sys; sys.argv = ['mh', '--help']; import mh.__main__"],
                           cwd=repo, capture_output=True, text=True, check=True)
        self.assertEqual(r.stdout, "")
        r = subprocess.run([sys.executable, "-c", "import sys; sys.argv = ['mh', '--help']; from mh.__main__ import main; main()"],
                           cwd=repo, capture_output=True, text=True)
        self.assertEqual(r.stdout.count("usage: mh"), 1)


class Push(unittest.TestCase):
    def test_commands(self):
        from . import push
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            (home / ".claude/projects").mkdir(parents=True)
            cmds = push.commands("server", [home / ".claude/projects", home / ".codex/sessions"], home=home)
            skipped = push.commands("server", [home / ".claude/projects"], home=home,
                                    skip={home / ".claude/projects": ["-w/b.jsonl", "-w/a.jsonl"]})
        self.assertEqual(skipped[1][1:4], ["-a", "--exclude=/-w/a.jsonl", "--exclude=/-w/b.jsonl"])   # 空会话不推（11-27）
        self.assertEqual(len(cmds), 2)                                # 本机没有的目录不推（不会把服务机那份清空）
        self.assertTrue(cmds[0][-1].endswith("mkdir -p .claude/projects"))
        self.assertEqual(cmds[1][-2:], [f"{home}/.claude/projects/", "server:.claude/projects/"])
        self.assertNotIn("--delete", cmds[1])                         # 服务机上别的文件不碰
        self.assertIn("--exclude=/*/memory", cmds[1])                 # 宿主自己的记忆不推（会盖掉服务机那份）
        self.assertEqual(push.commands("server", [], home=home), [])

    def test_commands_file_root(self):
        """单独点名的库（agy 的 summaries）拍快照、按客户端另起名字推：不盖服务机那份，也不带 -wal。"""
        from . import push
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as stage:
            home = Path(d)
            a = home / ".gemini/antigravity-cli"
            (a / "brain").mkdir(parents=True)
            db = a / "conversation_summaries.db"
            live = sqlite3.connect(db)
            live.execute("PRAGMA journal_mode=wal")
            live.execute("CREATE TABLE s(title TEXT)")
            live.execute("INSERT INTO s VALUES('还在 wal 里')")
            live.commit()
            cmds = push.commands("server", [a / "brain", db], home=home, stage=stage, client="laptop")
            got = sqlite3.connect(cmds[2][-2])
            rows = got.execute("SELECT title FROM s").fetchall()
            mode = got.execute("PRAGMA journal_mode").fetchone()[0]
            got.close()
            live.close()
        self.assertTrue(cmds[0][-1].endswith("mkdir -p .gemini/antigravity-cli/brain .gemini/antigravity-cli"))
        self.assertEqual(cmds[2][-1], "server:.gemini/antigravity-cli/conversation_summaries.mh-laptop.db")
        self.assertEqual((rows, mode), ([("还在 wal 里",)], "delete"))
        self.assertEqual(len(cmds), 3)

    def test_unknown_arguments_do_not_start(self):
        from . import push, tunnel
        for mod in (push, tunnel):
            with self.assertRaises(SystemExit) as got:
                mod.main(["--help"])
            self.assertEqual(got.exception.code, mod.__doc__)

    def test_skip_is_literal_for_rsync(self):
        """跳过的路径按字面交给 rsync：目录名里有方括号、星号的会话照样不推（12-07 astra 二审）。"""
        import subprocess
        from . import push
        with tempfile.TemporaryDirectory() as d:
            src, dst = Path(d) / ".dsh/sessions", Path(d) / "dst"
            skip = ["p/[x]1", "p/a*b", "p/s]x", "p/b\\s", "p/q?z", "p/[m]\\n"]       # astra 三审：只有右方括号、反斜线的也要对上
            keep = ["p/x1", "p/ab", "p/s\\]x", "p/bs", "p/qaz", "p/mn"]
            for rel in skip + keep:
                (src / rel).mkdir(parents=True, exist_ok=True)
                (src / rel / "s.zstd").write_text("x")
            cmd = push.commands("server", [src], home=Path(d), skip={src: skip})[1]
            args = [a for a in cmd if a.startswith("--exclude=")]
            subprocess.run(["rsync", "-a", *args, f"{src}/", f"{dst}/"], check=True)
            got = sorted(str(p.parent.relative_to(dst)) for p in dst.rglob("*.zstd"))
        self.assertEqual(got, sorted(keep))

    def test_marked_sessions_excluded_anywhere(self):
        """名单里的会话号整段不推，按名字认、不看原件在不在（astra 五审：只剩附属目录、AGY 孤立的会话库、扫描后才写的原件）。"""
        import subprocess
        from . import push
        sid, dsh_id = "0000000a-0000-4000-8000-00000000000a", "web-[1]*b"
        with tempfile.TemporaryDirectory() as d:
            src, dst = Path(d) / "src", Path(d) / "dst"
            gone = [f"proj/{sid}/subagents/a.jsonl", f"conversations/{sid}.db", f"rollout-x-{sid}.jsonl",
                    f"p/{dsh_id}/session.v4.jsonl.zstd"]
            keep = ["proj/0000000b-0000-4000-8000-00000000000b.jsonl", "p/web-1b/session.v4.jsonl.zstd"]
            for rel in gone + keep:
                (src / rel).parent.mkdir(parents=True, exist_ok=True)
                (src / rel).write_text("x")
            cmd = push.commands("server", [src], home=Path(d), sessions=[sid, dsh_id])[1]
            args = [a for a in cmd if a.startswith("--exclude=")]
            subprocess.run(["rsync", "-a", *args, f"{src}/", f"{dst}/"], check=True)
            got = sorted(str(p.relative_to(dst)) for p in dst.rglob("*") if p.is_file())
        self.assertEqual(got, sorted(keep))

    def test_unreadable_session_marks_stop_transfer(self):
        from unittest.mock import patch
        from . import push
        from ..engram.observe import clean
        with patch.object(push, "_skip", return_value={}), patch.object(clean, "marks", side_effect=PermissionError("fixture")), \
                patch.object(push, "commands") as commands:
            self.assertEqual(push.once("server", log=io.StringIO()), 1)
            commands.assert_not_called()

    def test_once_holds_when_unplugged_scan_fails(self):
        """配了 [connect].unplugged 时判定出错：这一轮不推（全推会把不接 mh 的原文带过去）；没配照常全推。"""
        from unittest.mock import patch
        from . import push
        from ..engram.observe import clean
        from ..engram.store import instance
        log = io.StringIO()
        with patch.object(clean, "excludes", side_effect=RuntimeError("坏了")), \
                patch.object(instance, "UNPLUGGED", ("/bench",)), \
                patch.object(push, "commands", side_effect=AssertionError("不该推")):
            self.assertEqual(push.once("server", log=log), 1)
        self.assertIn("这一轮不推", log.getvalue())
        with patch.object(clean, "excludes", side_effect=RuntimeError("坏了")), patch.object(instance, "UNPLUGGED", ()):
            self.assertEqual(push._skip([], log), {})

    def test_commands_unreadable_db(self):
        from . import push
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as stage:
            home = Path(d)
            (home / "a").mkdir()
            (home / "a/x.db").write_text("不是库" * 100)
            log = io.StringIO()
            cmds = push.commands("server", [home / "a/x.db"], home=home, stage=stage, client="c", log=log)
        self.assertIsNone(cmds[1])
        self.assertIn("拍快照不成", log.getvalue())


class CleanTest(unittest.TestCase):
    def test_client_clean_off_by_default(self):
        """客户端推送顺带的空会话清理缺省关（用户 2026-12-03）。"""
        from unittest.mock import patch
        from . import push
        from ..engram.observe import clean
        from ..engram.store import instance
        with patch.object(instance, "CLEAN_EMPTY", False), patch.object(clean, "clean_client") as c:
            push.clean(log=io.StringIO())
            c.assert_not_called()
        with patch.object(instance, "CLEAN_EMPTY", True), patch.object(clean, "clean_client", return_value=[]) as c:
            push.clean(log=io.StringIO())
            c.assert_called_once()


if __name__ == "__main__":
    unittest.main()
