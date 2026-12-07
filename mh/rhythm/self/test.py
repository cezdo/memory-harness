"""self 的程序部分（design/rhythm/self/设计.md）：读便签、判到点、挑哪张叫醒、醒来眼前的东西、核查自己做了什么、手记一节。
不起 claude。"""
import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from . import REPO, ROOT, confine, TO_USER, awaken, due, hosts, notes, own_actions, pick, post, section, thread, turns, wakes
from ...engram import store
from .hosts import claude
from .hosts.codex_test import CodexTest


class SelfTest(unittest.TestCase):
    def test_default_host(self):
        """便签不写 host 时缺省 codex（2026-12-03，之前 claude）；实例配置 [self].host 可改，不认识的不用。"""
        import os, sys
        code = "from mh.rhythm.self import hosts; print(hosts.DEFAULT)"
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "instance.toml"
            run = lambda: subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                                         env={**os.environ, "MH_INSTANCE": str(cfg)}, cwd=REPO).stdout.strip()
            self.assertEqual(run(), "codex")
            cfg.write_text('[self]\nhost = "claude"\n')
            self.assertEqual(run(), "claude")
            cfg.write_text('[self]\nhost = "nope"\n')
            self.assertEqual(run(), "codex")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "self"
        self.db = Path(self.tmp.name) / "engram.db"          # 不建：section 读不到库就不列轮次
        (self.root / "便签" / "撕了").mkdir(parents=True)

    def note(self, name, text):
        (self.root / "便签" / f"{name}.md").write_text(text)

    def test_notes(self):
        self.note("命名影子", "at: 2026-11-22\n---\n我想看命名影子攒了几次。\n上次看到 4 次。\n")
        self.note("探索", "every: 7d\n\n---\n看看 mh 的现状。")
        self.note("挂线", "every: 14d\ntopics: 100\n---\n整体看挂线。")
        self.note("怪", "下周二\nat: 2026-11-30\n---\n正文")
        self.note("没有头", "只有正文")
        self.note("别的宿主", "host: unknown\nhost: codex\n---\n还没接入的宿主认不出")
        (self.root / "便签" / "撕了" / "旧.md").write_text("at: 2026-11-01\n---\n撕掉的不算")
        got = {n["name"]: n for n in notes(self.root)}
        self.assertEqual(sorted(got), ["别的宿主", "命名影子", "怪", "挂线", "探索", "没有头"])
        self.assertEqual((got["挂线"]["every"], got["挂线"]["topics"], got["挂线"]["bad"]), (14, 100, []))
        self.assertEqual((got["别的宿主"]["bad"], got["别的宿主"]["host"]), (["host: unknown"], "codex"))
        self.assertEqual(got["探索"]["host"], hosts.DEFAULT)
        self.assertEqual(got["命名影子"]["at"], date(2026, 11, 22))
        self.assertEqual(got["命名影子"]["body"], "我想看命名影子攒了几次。\n上次看到 4 次。")
        self.assertEqual(got["探索"]["every"], 7)
        self.assertEqual((got["怪"]["bad"], got["怪"]["at"]), (["下周二"], date(2026, 11, 30)))
        self.assertEqual((got["没有头"]["at"], got["没有头"]["every"], got["没有头"]["body"]), (None, None, "只有正文"))

    def test_due(self):
        at = {"at": date(2026, 11, 22), "every": None}
        self.assertFalse(due(at, datetime(2026, 11, 21, 23)))
        self.assertTrue(due(at, datetime(2026, 11, 22, 0, 5)))
        self.assertFalse(due(at, datetime(2026, 11, 23), woke=datetime(2026, 11, 22, 9)))      # 醒过就不再算
        every = {"at": None, "every": 7}
        self.assertTrue(due(every, datetime(2026, 11, 8)))                                     # 没醒过
        self.assertFalse(due(every, datetime(2026, 11, 14), woke=datetime(2026, 11, 8)))
        self.assertTrue(due(every, datetime(2026, 11, 15), woke=datetime(2026, 11, 8)))
        self.assertFalse(due({"at": None, "every": None}, datetime(2026, 11, 8)))
        many = {"at": None, "every": 14, "topics": 80}                                         # 按数量：上次醒以来新话题满 N 个
        woke = datetime(2026, 11, 8)
        self.assertFalse(due(many, datetime(2026, 11, 10), woke=woke, count=lambda s: 79))
        self.assertTrue(due(many, datetime(2026, 11, 10), woke=woke, count=lambda s: 80))
        self.assertTrue(due(many, datetime(2026, 11, 22), woke=woke, count=lambda s: 3))       # 时间先到也算
        self.assertFalse(due(many, datetime(2026, 11, 10), woke=woke))                         # 没给数法不按数量判

    def test_host_header(self):
        self.note("旧字段", "谁：codex\n宿主：codex\n到：2026-11-09\n每：7 天\n---\n中文键不再认（11-08 起键一律英文）")
        self.note("新字段", "host: codex\n---\n选承载的部分")
        got = {n["name"]: n for n in notes(self.root)}
        self.assertEqual(got["旧字段"]["bad"], ["谁：codex", "宿主：codex", "到：2026-11-09", "每：7 天"])
        self.assertEqual((got["新字段"]["host"], got["新字段"]["bad"]), ("codex", []))

    @patch.object(confine, "ready", lambda: "")             # 沙箱在不在由 test_confine 管；没有 bwrap 的机器（macOS）也照样判先后
    def test_pick(self):
        slog = Path(self.tmp.name) / "shiori.jsonl"
        free, now = (lambda: False), datetime(2026, 11, 22, 10)
        self.assertEqual(pick(now, {}, self.root, free, db=self.db, shiori_log=slog), (None, ""))   # 没有便签也没有新念头
        self.note("晚", "at: 2026-11-21\n---\n晚到的")
        self.note("早", "at: 2026-11-09\n---\n早到的")
        self.note("周", "every: 7d\n---\n每周")
        st = {"woke": {"周": "2026-11-20T10:00:00"}}
        self.assertEqual(pick(now, st, self.root, free, db=self.db, shiori_log=slog)[0]["name"], "早")      # 到点最早的先叫
        self.assertIsNone(pick(now, {**st, "run": {"note": "x"}}, self.root, free, db=self.db, shiori_log=slog)[0])   # 有一次醒来还没收
        self.assertIsNone(pick(now, st, self.root, lambda: True, db=self.db, shiori_log=slog)[0])           # 额度吃紧
        full = {**st, "log": ["2026-11-22T01:00:00", "2026-11-22T04:00:00", "2026-11-22T07:00:00"]}
        self.assertIn("醒了 3 次", pick(now, full, self.root, free, db=self.db, shiori_log=slog)[1])        # 自我交流要少
        st2 = {**st, "retry": {"早": "2026-11-23T00:00:00"}}
        self.assertEqual(pick(now, st2, self.root, free, db=self.db, shiori_log=slog)[0]["name"], "晚")     # 没正常结束的隔一天再叫
        # 白天留下了 wonder 念头：没有文件便签到点时，叫醒无题的“独处”；刚独处过不满 1 天则先不叫
        from ...engram.observe import shiori
        from datetime import timezone
        shiori.record("好奇为什么会锚定数字", "wonder", session="s1", host="claude", cwd="/w", log=slog,
                      now=datetime(2026, 11, 22, 1, tzinfo=timezone.utc))
        st_quiet = {"woke": {"早": "2026-11-22T08:00:00", "晚": "2026-11-22T08:00:00", "周": "2026-11-20T10:00:00"}}
        got_sol = pick(now, st_quiet, self.root, free, db=self.db, shiori_log=slog)[0]
        self.assertEqual((got_sol["name"], got_sol["solitude"]), ("独处", True))
        st_just_woke = {**st_quiet, "woke": {**st_quiet["woke"], "独处": "2026-11-22T02:00:00"}}
        self.assertIsNone(pick(now, st_just_woke, self.root, free, db=self.db, shiori_log=slog)[0])

    def test_thread(self):
        class Host:
            NAME, ok = "claude", True
            new_session = staticmethod(lambda: "new")
            def resumable(self, s):
                raise AssertionError("记录能接不等于缓存命中，当前不应按它自动续接")
        h = Host()
        self.assertEqual(thread({}, "探索", h), ("new", False, None))
        self.assertEqual(thread({"threads": {"探索": "abc"}}, "探索", h), ("new", False, "abc"))          # 旧的存法保留来路
        self.assertEqual(thread({"threads": {"探索": {"host": "claude", "session": "abc"}}}, "探索", h), ("new", False, "abc"))
        self.assertEqual(thread({"threads": {"探索": {"host": "codex", "session": "abc"}}}, "探索", h), ("new", False, "abc"))  # 换了宿主
        h.ok = False
        self.assertEqual(thread({"threads": {"探索": "abc"}}, "探索", h), ("new", False, "abc"))       # 太长了另开一段
        for host in hosts.HOSTS.values():
            new, resumed, prev = thread({"threads": {"探索": {"host": host.NAME, "session": "old"}}}, "探索", host)
            self.assertEqual((resumed, prev), (False, "old"))
            self.assertNotEqual(new, "old")

    def test_claude_resumable(self):
        h = Path(self.tmp.name) / "home"
        (h / "projects" / "p").mkdir(parents=True)
        self.assertFalse(claude.resumable("abc", h))
        (h / "projects" / "p" / "abc.jsonl").write_text("{}\n")
        self.assertTrue(claude.resumable("abc", h))
        (h / "projects" / "p" / "abc.jsonl").write_text("x" * claude.RESUME_BYTES)
        self.assertFalse(claude.resumable("abc", h))

    def test_awaken(self):
        slog = Path(self.tmp.name) / "shiori.jsonl"
        n = {"name": "探索", "path": self.root / "便签/探索.md", "at": None, "every": 7, "body": "看看 mh 的现状。"}
        got = awaken(n, datetime(2026, 11, 15, 10), self.root / "2026-11-15-探索", False, "abc",
                     datetime(2026, 11, 8, 1), self.root / "草稿", db=self.db, shiori_log=slog)
        self.assertTrue(got.startswith("看看 mh 的现状。"))                                      # 便签在前，是我自己的话
        self.assertIn("every: 7d，上次醒在 11-08 01:00", got)
        self.assertIn("另开一段", got)
        self.assertNotIn("太长了", got)
        self.assertIn("草稿纸", got)
        self.assertIn("读（含记忆库、其他目录与网络）不做限制", got)
        self.assertIn("最近的经历与念头", got)
        self.assertNotIn("main 在", got)                                                       # 普通醒来不再塞 mh 运维快照
        self.assertNotIn("不会被采进记忆", got)                                                 # 那句只属于旧的方向探索
        from ...engram.observe.label import wake_note
        self.assertEqual(wake_note(got), "探索")                                               # form 按它把会话挂到便签那条线
        # 无题独处醒来：wake_note 同样认出“独处”，且眼前带出白天留下的 wonder 念头
        from ...engram.observe import shiori
        from datetime import timezone
        shiori.record("好奇两处设计为什么自相似", "wonder", session="s9", host="agy", cwd="/w", log=slog,
                      now=datetime(2026, 11, 15, 1, tzinfo=timezone.utc))
        sol = {"name": "独处", "path": None, "body": "自由追问。", "solitude": True}
        got_sol = awaken(sol, datetime(2026, 11, 15, 10), self.root / "2026-11-15-独处", False, None,
                         None, self.root / "草稿", db=self.db, shiori_log=slog)
        self.assertEqual(wake_note(got_sol), "独处")
        self.assertIn("好奇两处设计为什么自相似", got_sol)
        # 方向探索仍附 mh 运维现状
        ops = {"name": "方向探索", "path": self.root / "便签/方向探索.md", "at": None, "every": 28, "body": "回访。"}
        self.assertIn("main 在", awaken(ops, datetime(2026, 11, 15, 10), self.root / "2026-11-15-方向探索", False, None,
                                        None, self.root / "草稿", db=self.db, shiori_log=slog))
        # 上一次没正常结束：此刻里写明接着哪次、目录和草稿纸在哪，不从头来（2026-11-15）
        broken = {"dir": str(self.root / "2026-11-14-探索"), "logs": "/data/self-runs/2026-11-14-探索", "said": "hit your limit",
                  "timed_out": False, "at": "2026-11-14T01:52:48"}
        got = awaken(n, datetime(2026, 11, 15, 10), self.root / "2026-11-15-探索", False, "abc", None, self.root / "草稿",
                     broken, db=self.db, shiori_log=slog)
        self.assertIn("上一次醒来（2026-11-14 01:52）没有正常结束", got)
        self.assertIn("/data/self-runs/2026-11-14-探索/", got)
        self.assertIn("hit your limit", got)
        self.assertEqual(wake_note(got), "探索")
        # 夜晚读权限：Claude Code 放行 WebSearch 与 WebFetch
        self.assertIn("WebSearch", claude.TOOLS)
        self.assertIn("WebFetch", claude.TOOLS)

    def test_settle(self):
        """没正常结束的醒来由在场的会话收完：记成那次醒过，不再重叫（2026-11-15）。"""
        from . import settle
        st = {"retry": {"探索": "2026-11-16T03:53:44"}, "unfinished": {"探索": {"dir": "/s/2026-11-15-探索", "logs": "/l", "at": "2026-11-15T01:52:48"}}}
        self.assertIn("记成收完了", settle("探索", st))
        self.assertEqual(st, {"retry": {}, "unfinished": {}, "woke": {"探索": "2026-11-15T01:52:48"}})
        self.assertIn("没有没收完的", settle("探索", st))

    def test_own_actions(self):
        scratch = Path(self.tmp.name) / "草稿"
        acts = [("write", str(self.root / "2026-11-15-探索" / "结果.md")), ("write", str(scratch / "mh" / "x.py")),
                ("write", str(REPO / "AGENTS.md")), ("run", "git -C ~/memory-harness log -3"), ("run", "git commit -qm x"),
                ("run", "systemctl --user restart memory-harness-form")]
        outside, risky = own_actions(acts, self.root, scratch)
        self.assertEqual(outside, [str(REPO / "AGENTS.md")])
        self.assertEqual(len(risky), 2)
        # 沙箱开着写的记忆记录、带 -c 的 git、clean：Bash 里写的认不出路径，列命令（方向探索第 4 轮）
        listed = ["sqlite3 ~/.local/share/memory-harness/engram.db 'DELETE FROM attachment WHERE id=1'",
                  "cd ~/memory-harness && python3 -c 'from mh.engram import store; store.connect()'",
                  f"echo off >> {store.HOME}/observe-switch.jsonl",
                  "git -c user.name=x commit -qm y", "git -C a -c k=v push", "git clean -fdx", "git branch -D x"]
        quiet = [f"sqlite3 'file:{store.DEFAULT_DB}?mode=ro' 'SELECT 1'",
                 "python3 -c 'from mh.engram import store; store.connect(db, readonly=True)'",
                 "ls ~/memory-harness/design", "git -C ~/memory-harness log -3", "git branch -a"]
        _, risky = own_actions([("run", c) for c in listed + quiet], self.root, scratch)
        self.assertEqual(risky, listed)

    def test_others(self):
        """收尾时 self 里醒来以前就有的、没提交的改动，单独认出来（方向探索第 4 轮：在场时留的便签被算进醒来）。"""
        from . import others
        import time
        git = lambda *a: subprocess.run(["git", *a], cwd=self.root, capture_output=True, check=True)
        git("init", "-q")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "0")
        self.note("在场留的", "at: 2026-12-01\n---\n在场时留的。")
        time.sleep(0.05)
        since = datetime.now()
        time.sleep(0.05)
        d = self.root / "2026-11-15-探索"
        d.mkdir()
        (d / "结果.md").write_text("x")
        self.note("醒来留的", "every: 7d\n---\n醒来时留的。")
        self.assertEqual(others(self.root, d, since), ["便签/在场留的.md"])

    def test_claude_log(self):
        """Claude Code 的运行记录（stream-json）→ 自己做了什么、怎么结束的。"""
        logs = Path(self.tmp.name) / "logs"
        logs.mkdir()
        use = lambda name, **inp: json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": name, "input": inp}]}})
        (logs / "run.jsonl").write_text("\n".join([
            use("Write", file_path="/a/b.md"), use("Edit", file_path="/a/c.py"), use("Read", file_path="/a/d"),
            use("Bash", command="ls"), "not json",
            json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": " 留下了 x ", "session_id": "s1"})]))
        self.assertEqual(claude.actions(logs), [("write", "/a/b.md"), ("write", "/a/c.py"), ("run", "ls")])
        self.assertEqual(claude.outcome(logs), (True, "留下了 x", "s1"))
        self.assertEqual(claude.outcome(Path(self.tmp.name)), (False, "", ""))

    def test_hooks_home(self):
        h = claude.home(Path(self.tmp.name) / "home")
        s = json.loads((h / "settings.json").read_text())
        cmds = [x["command"] for v in s["hooks"].values() for g in v for x in g["hooks"]]
        self.assertTrue(all(str(REPO) in c for c in cmds))                                     # 只装 mh 自己的钩子
        self.assertFalse(s["autoMemoryEnabled"])
        self.assertIn("mh", json.loads((h / "mcp.json").read_text())["mcpServers"])
        self.assertFalse((h / ".credentials.json").exists())         # 认证不在这里配：launch 里经 invoke.claude_auth（长期令牌或链回）

    @unittest.skipUnless(shutil.which("bwrap"), "没有 bwrap")
    def test_confine(self):
        """醒着的进程只写得了 self、草稿纸、宿主给的和记忆自己的记录；别处只读，/tmp 是自己的一块。"""
        t = Path(self.tmp.name)
        logs, host, mind, other = t / "logs", t / "host", t / "data", t / "other"
        for d in (logs / confine.SCRATCHPAD, host, mind / "events", other):
            d.mkdir(parents=True)
        cred = t / "cred.json"
        cred.write_text("{}")
        (host / "cred.json").symlink_to(cred)
        got = confine.writable(self.root, logs, [host, host / "cred.json", t / "没有"], mind)
        self.assertEqual(got, [self.root.resolve(), (logs / confine.SCRATCHPAD).resolve(), host.resolve(), cred.resolve(),
                               (mind / "events").resolve()])                          # 链接绑指向的；不存在的跳过；日志本身不给
        targets = (self.root, logs / confine.SCRATCHPAD, mind / "events", logs, other, REPO)
        sh = "; ".join(f"echo x > {p}/self-confine-test 2>/dev/null" for p in targets) + f"; echo x > {cred}; pwd"
        out = subprocess.run(confine.wrap(["sh", "-c", sh], self.root, logs, [host, host / "cred.json"], mind),
                             capture_output=True, text=True, timeout=30).stdout.split()
        self.assertEqual(out, [str(self.root.resolve())])
        # 看外面真留下了什么（测试落在 /tmp 下，沙箱里的 /tmp 是另一块，写进去的不会出来）
        self.assertEqual([(p / "self-confine-test").exists() for p in targets], [True, True, True, False, False, False])
        self.assertEqual(cred.read_text(), "x\n")

    @unittest.skipUnless(Path(confine.SANDBOX_EXEC).exists(), "没有 sandbox-exec")
    def test_confine_seatbelt(self):
        """macOS（11-26）：Seatbelt 只限制写入，可写的清单和 bwrap 同一份；系统临时目录另外放行（测试落在其中，这里不放）。"""
        t = Path(self.tmp.name)
        logs, host, mind, other = t / "logs", t / "host", t / "data", t / "other"
        for d in (logs / confine.SCRATCHPAD, host, mind / "events", other):
            d.mkdir(parents=True)
        paths = confine.writable(self.root, logs, [host], mind)
        targets = (self.root, logs / confine.SCRATCHPAD, host, mind / "events", logs, other)
        sh = "; ".join(f"echo x > {p}/self-confine-test 2>/dev/null" for p in targets) + "; echo done"
        out = subprocess.run([confine.SANDBOX_EXEC, "-p", confine.profile(paths), "sh", "-c", sh],
                             capture_output=True, text=True, timeout=30).stdout.split()
        self.assertEqual(out, ["done"])                                          # 写 /dev/null 照常
        self.assertEqual([(p / "self-confine-test").exists() for p in targets], [True, True, True, True, False, False])
        self.assertIn('(subpath "/x/a\\"b")', confine.profile([Path('/x/a"b')]))  # 路径里的引号转义

    def test_hosts_contract(self):
        """每个接入的宿主都实现了接入标准里的那组函数。"""
        for name, m in hosts.HOSTS.items():
            self.assertEqual(m.NAME, name)
            self.assertTrue(isinstance(getattr(m, "MODEL", None), str) and m.MODEL, f"{name}.MODEL")
            for f in ("ready", "new_session", "resumable", "launch", "outcome", "actions"):
                self.assertTrue(callable(getattr(m, f, None)), f"{name}.{f}")
        self.assertIn(hosts.DEFAULT, hosts.HOSTS)

    def test_section(self):
        now = datetime(2026, 11, 22, 10)
        self.assertEqual(section("/elsewhere", now, self.root, {}, {}), [])                    # 只给 memory-harness
        self.note("命名影子", "at: 2026-11-22\n---\n我想看命名影子攒了几次。")
        self.note("还早", "at: 2026-12-01\n---\n还没到")
        self.note("怪", "下周二\n---\n正文")
        w = self.root / "2026-11-15-探索"
        w.mkdir()
        (w / TO_USER).write_text("x")
        (w / "核查.md").write_text("- 越界：**有**\n")
        (self.root / "2026-10-01-太早").mkdir()
        (self.root / "2026-11-15-探索-2").mkdir()
        (self.root / "2026-11-20-日常独处").mkdir()                                            # 没有写信且没有越界：不进手记
        (self.root / "不是醒来").mkdir()
        self.assertEqual([n for _, n, _ in wakes(self.root)], ["太早", "探索", "探索", "日常独处"])
        got = "\n".join(section(REPO, now, self.root, {}, {}, self.db))
        self.assertIn("到点的便签", got)
        self.assertIn("命名影子攒了几次", got)
        self.assertNotIn("还没到", got)
        self.assertIn("认不出的条件：下周二", got)
        self.assertIn("11-15 醒来（探索）", got)
        self.assertNotIn("日常独处", got)
        self.assertIn(TO_USER, got)
        self.assertIn("核查：越界", got)
        self.assertNotIn("太早", got)
        from . import mark_read
        st_read = {}
        mark_read("2026-11-15-探索", st=st_read)
        (w / "核查.md").write_text("- 越界：没有\n")
        self.assertNotIn("11-15 醒来（探索）", "\n".join(section(REPO, now, self.root, {}, st_read, self.db)))
        self.assertNotIn("命名影子攒了几次", "\n".join(section(REPO, now, self.root, {"命名影子": datetime(2026, 11, 22, 9)}, {}, self.db)))
        busy = {"run": {"note": "命名影子", "started": "2026-11-22T09:00:00", "dir": str(self.root / "2026-11-22-命名影子")}}
        got = "\n".join(section(REPO, now, self.root, {}, busy, self.db))
        self.assertIn("醒着：命名影子", got)
        self.assertNotIn("命名影子.md", got)                                                    # 醒着的那张不再列成到点

    def test_post(self):
        """写给用户的发到预览站同名分类（11-23）：醒着的不发，发过的不重发，内容改了重发，发不出去下次再来。"""
        now = datetime(2026, 11, 23, 22)
        for d in ("2026-11-21-用一用", "2026-11-23-用一用-dsh", "2026-11-01-太早"):
            (self.root / d).mkdir()
            (self.root / d / TO_USER).write_text(d)
        (self.root / "2026-11-22-命名影子").mkdir()                                            # 没写信的不发
        calls = []
        pub = lambda path, name, cat: calls.append((path.parent.name, name, cat)) or "id" + str(len(calls))   # noqa: E731
        st = {"run": {"dir": str(self.root / "2026-11-23-用一用-dsh")}}
        self.assertEqual(post(self.root, st, now, pub), ["2026-11-21-用一用"])
        self.assertEqual(calls, [("2026-11-21-用一用", "2026-11-21-用一用.md", Path(TO_USER).stem)])
        st.pop("run")
        self.assertEqual(post(self.root, st, now, pub), ["2026-11-23-用一用-dsh"])
        self.assertEqual(post(self.root, st, now, pub), [])                                      # 发过的不重发
        (self.root / "2026-11-21-用一用" / TO_USER).write_text("改过")
        self.assertEqual(post(self.root, st, now, lambda *a: None), [])                          # 发不出去：不记
        self.assertEqual(post(self.root, st, now, pub), ["2026-11-21-用一用"])
        self.assertIn("预览站", "\n".join(section(REPO, now, self.root, {}, st, self.db)))

    def turn_rows(self, rows):
        """往临时库里放轮次：[(会话, cwd, 开始时刻)]。"""
        conn = store.connect(self.db)
        for i, (ses, cwd, started) in enumerate(rows, 1):
            conn.execute("INSERT OR IGNORE INTO session_detail VALUES (?, 'claude', ?, '', 'main', '', ?, '', '')", (1000 + i, ses, cwd))
            conn.execute("INSERT INTO occurrence VALUES (?, 'turn', ?, ?, 'turn', 0, '{}', '?', 0, 0, 'ok', '', '{}')", (i, started, started))
            conn.execute("INSERT INTO turn_detail(occurrence, text, source, session, ordinal, closed, ending, prev, address, origin, host_kind)"
                         " VALUES (?, '', 'claude', ?, ?, 1, '', 0, '', 'human', '')", (i, ses, i))
        conn.commit()
        conn.close()

    def test_turns(self):
        now = datetime(2026, 11, 22, 10)
        self.assertEqual(turns(now, self.db), (0, 0))                                          # 没有库
        self.turn_rows([("外", "/home/u/proj", "2026-11-20T01:00:00Z")])
        self.assertEqual(turns(now, self.db), (0, 1))
        self.assertNotIn("轮次", "\n".join(section(REPO, now, self.root, {}, {}, self.db)))      # self 一轮都没有：不列
        self.assertEqual(section(REPO, now, self.root, {}, {}, self.db), [])                   # 没别的事，仍是空
        self.db.unlink()
        self.turn_rows([("外", "/home/u/proj", "2026-11-20T01:00:00Z"),
                        ("外", "/home/u/proj", "2026-11-21T01:00:00.123Z"),
                        ("醒", str(ROOT), "2026-11-21T02:00:00Z"),
                        ("醒", str(ROOT), "2026-11-01T02:00:00Z"),                            # 窗口外
                        ("醒", str(ROOT), "?unknown")])                                       # 时刻不知道的不算
        self.assertEqual(turns(now, self.db), (1, 2))
        self.assertIn("- 最近 7 天的轮次：self 1，别的工作区 2", section(REPO, now, self.root, {}, {}, self.db))

    def test_recent_world_with_db(self):
        """醒来眼前的经历视野（2026-11-29）：读库列出外面的新话题与偶然浮现的旧话题，排除 self 自己的话题。"""
        from . import world
        conn = store.connect(self.db)
        for i, (ses, cwd, ts, name, topic) in enumerate([
            ("s_new", "/home/u/proj", "2026-11-28T05:00:00Z", "加密切换", "完成注册表加密"),
            ("s_old", "/home/u/proj", "2026-10-08T05:00:00Z", "旧话题", "示例旧事"),
            ("s_self", str(ROOT), "2026-11-28T06:00:00Z", "自语测试", "不该算外面新经历"),
        ], 1):
            conn.execute("INSERT INTO session_detail VALUES (?, 'claude', ?, '', 'main', '', ?, '', '')", (2000 + i, ses, cwd))
            conn.execute("INSERT INTO occurrence VALUES (?, 'act', ?, ?, 'form', 0, '{}', '?', 0, 0, 'ok', '', '{}')", (100 + i, ts, ts))
            conn.execute("INSERT INTO session_entry VALUES (?, ?, 0, 'claude', ?, ?, ?, '[]', '[]', '[]')", (i, 100 + i, ses, name, topic))
        conn.execute('INSERT INTO topic_line VALUES (9, 101, "主线", "proj", "", "?n/a", "[]")')
        conn.execute("INSERT INTO attachment VALUES (1, 101, 1, 9, '')")
        conn.commit()
        conn.close()
        got = world.recent_world(since=datetime(2026, 11, 25, 0), now=datetime(2026, 11, 29, 12),
                                 db=self.db, shiori_log=Path(self.tmp.name) / "empty.jsonl")
        self.assertIn("L9:T1 加密切换：完成注册表加密", got)
        self.assertIn("旧话题：示例旧事", got)
        self.assertNotIn("自语测试", got)


if __name__ == "__main__":
    unittest.main()
