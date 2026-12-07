"""推送自己的送达去重；不调用模型、词性服务或正式库。"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ...engram import store as st
from .. import track
from . import associate as a


class SentWordsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 'test.db'
        self.conn = st.connect(self.db)
        self.addCleanup(lambda: self.conn.close())
        for target, value in (
            ('mh.synapse.push.pos.tag', lambda texts: [[(w, 'nz', 0, 0) for w in texts[0].split()]]),
            ('mh.synapse.push.associate.cached', lambda conn: {'idx': SimpleNamespace(k={}), 'stmts': '', 'nodes': ''}),
            ('mh.synapse.push.associate.spans', lambda *args: ([], {}, {'level': None}, {})),
            ('mh.synapse.push.associate.combo', lambda *args: None),
            ('mh.synapse.push.associate.listed', lambda *args: {}),
            ('mh.synapse.push.associate.nudge', lambda *args: False),       # 提醒判 yorimichi 另测（YorimichiTest）
        ):
            self.enterContext(patch(target, value))

    def call(self, text, session='s'):
        return a.associate(self.conn, text, session=session)

    def record(self, rec, session='s'):
        track.use(self.conn, 'v0.12', 'associate', {'associate': rec}, '', {},
                  session=session, purpose='prefetch', channel='push')

    def test_missing_once_persists_and_only_new_words(self):
        self.assertIn('OpenClaw', self.call('OpenClaw')[0])
        self.conn.close()
        self.conn = st.connect(self.db)
        self.assertIsNone(self.call('openclaw'))
        got = self.call('OpenClaw thinkterm')
        self.assertIn('thinkterm', got[0])
        self.assertNotIn('OpenClaw', got[0])
        q = json.loads(self.conn.execute('SELECT query FROM use_detail ORDER BY occurrence DESC LIMIT 1').fetchone()[0])
        self.assertEqual(q['associate']['missing'], ['OpenClaw', 'thinkterm'])
        self.assertEqual(q['associate']['sent_words'], ['thinkterm'])
        self.assertIsNone(self.call('OpenClaw', session='other'))          # 说过“没印象”的词，别的会话也不再说（10-30）
        self.assertIn('thinkterm2', self.call('thinkterm2', session='other')[0])

    def test_legacy_missing_and_delivered_words(self):
        self.record({'shadow': True, 'missing': ['OpenClaw'], 'used': ['shadowword']})
        self.record({'shadow': False, 'used': ['thinkterm']})
        self.assertEqual(a._sent_words(self.conn, 's'), {'openclaw', 'thinkterm'})
        self.assertIsNone(self.call('OpenClaw thinkterm'))
        self.assertIn('shadowword', self.call('shadowword')[0])

    def test_new_shadow_does_not_consume_word(self):
        self.record({'shadow': True, 'missing': ['OpenClaw'], 'sent_words': []})
        self.assertIn('OpenClaw', self.call('OpenClaw')[0])

    def test_no_session_does_not_share_dedup(self):
        self.assertIsNotNone(self.call('OpenClaw', session=''))
        self.assertIsNotNone(self.call('OpenClaw', session=''))

    def test_recalled_word_also_obeys_sent_words(self):
        self.record({'shadow': False, 'sent_words': ['OpenClaw']})
        data = {'idx': SimpleNamespace(k={}, match=lambda text: {}), 'stmts': 'openclaw', 'nodes': ''}
        terms = [{'t': 'OpenClaw', 'ok': True, 'tier': '专名'}]
        with patch.object(a, 'cached', return_value=data), \
                patch.object(a, 'spans', return_value=(terms, {'OpenClaw': set()}, {'level': None}, {})), \
                patch.object(a, 'DELIVER', {'专名'}), \
                patch('mh.synapse.push.yorimichi.state', return_value={'width': 1}):     # 允许拐才送达
            self.assertIsNone(self.call('OpenClaw'))
        q = json.loads(self.conn.execute('SELECT query FROM use_detail ORDER BY occurrence DESC LIMIT 1').fetchone()[0])
        self.assertEqual(q['associate']['skip'], '同词已送达')
        self.assertEqual(q['associate']['sent_words'], [])


    def test_no_old_j(self):
        """旧 J 退役（2026-10-23）：联想只记一条足迹，不再另开旧 J 的影子。"""
        k = {('s', 1): {'h': 'L1:T1:S1', 'text': '陈述 Foo', 'anchor': '2026-10-20', 'workspace': 'w', 'holder': '', 'name': '甲话题'}}
        data = {'idx': SimpleNamespace(k=k, match=lambda text: {}), 'stmts': 'foo', 'nodes': ''}
        terms = [{'t': 'Foo', 'ok': True, 'tier': '专名'}]
        with patch.object(a, 'cached', return_value=data), \
                patch.object(a, 'spans', return_value=(terms, {'Foo': set(k)}, {'level': None}, {})), \
                patch.object(a, 'clues', return_value='线索'):
            self.call('Foo')
        rows = [json.loads(q)['associate'] for (q,) in self.conn.execute('SELECT query FROM use_detail')]
        self.assertEqual(len(rows), 1)
        self.assertFalse(any(q.get('old_j') for q in rows))



class HookOutputTest(unittest.TestCase):
    def test_unplugged_dir_is_silent(self):
        """不接 mh 的目录（[connect].unplugged，2026-11-14）：手记不推，联想不出声，开关命令也不认（照常发给模型）。"""
        import io
        from ...engram.store import instance
        from .. import push
        with patch.object(instance, "UNPLUGGED", ("/t/x",)), patch("mh.synapse.library", lambda: 1 / 0):
            self.assertEqual(push.hook(None, {"cwd": "/t/x", "session_id": "s"}), {})
            for prompt in ("随便聊聊", "/no-souhatsu"):
                out = io.StringIO()
                self.assertIsNone(a.hook(io.StringIO(json.dumps({"prompt": prompt, "session_id": "s", "cwd": "/t/x/a"})), out))
                self.assertEqual(out.getvalue(), "")

    def test_message_on_its_own_line(self):
        """Claude Code 显示 systemMessage 时前面加“UserPromptSubmit says:”：另起一行；codex 不加（用户 10-30）。"""
        import io
        for host, head in (("claude", "\n[Souhatsu]"), ("codex", "[Souhatsu]")):
            out = io.StringIO()
            with patch("mh.synapse.library", lambda: None), patch.object(a, "associate", lambda *x: ("上下文", "[Souhatsu] 1> 话题")):
                a.hook(io.StringIO(json.dumps({"prompt": "随便聊聊", "session_id": "s", "host": host})), out)
            got = json.loads(out.getvalue())
            self.assertTrue(got["systemMessage"].startswith(head), host)
            self.assertEqual(got["hookSpecificOutput"]["additionalContext"], "上下文")


class RecentTest(unittest.TestCase):
    """最近停下的几件事：fork 去重、一行的写法、送手记时去掉当前会话。"""

    def item(self, session, first, last, title='?unknown', said='接着做'):
        from datetime import datetime
        human = [{'text': first, 'user': '第一句', 'started': '2026-10-24T01:00:00Z'},
                 {'text': first + 'x', 'user': said, 'started': '2026-10-24T02:00:00Z'}]
        return {'source': 'claude', 'session': session, 'title': title, 'human': human,
                'last': datetime.fromisoformat(last)}

    def test_forks_collapse_to_latest(self):
        from . import recent
        items = [self.item('b', 't1', '2026-10-24T03:00:00+00:00'), self.item('a', 't1', '2026-10-24T02:00:00+00:00'),
                 self.item('c', 't2', '2026-10-24T01:00:00+00:00')]
        self.assertEqual([x['session'] for x in recent.dedupe(items)], ['b', 'c'])

    def test_workspace_long_segment(self):
        from .. import push
        long = Path.home() / "x" / ("A" * 300) / "b"            # dsh run_code 里的 base64 被认成路径（2026-11-08）：不抛 Errno 36
        self.assertIsInstance(push.workspace(long), str)

    def test_short_session(self):
        from . import recent
        self.assertEqual(recent.short('session-bd60a834-xx'), 'bd60a834')    # dsh：去掉 session- 再截（2026-11-08）
        self.assertEqual(recent.short('504cab11-cbc5'), '504cab11')

    def test_line_falls_back_to_first_words_and_cuts(self):
        from . import recent
        x = self.item('a', 't', '2026-10-24T03:00:00+00:00', said='长' * 80)
        got = recent.line(x, 'L44:T1', '提交说明')
        self.assertIn('第一句（2 轮，L44:T1）', got)
        self.assertIn('最后提交：提交说明；你最后说：' + '长' * recent.SAID + '……', got)

    def test_foreign_sessions_that_crossed(self):
        """别处开的会话：只收比本区第 n+1 条还近、碰过本区的；那一行标出在哪开的（2026-10-26）。"""
        from unittest import mock
        from . import recent
        own = [self.item(f'o{i}', f'o{i}', f'2026-10-24T0{5 - i}:00:00+00:00') for i in range(5)]
        far = [self.item('new', 'n', '2026-10-24T04:30:00+00:00'), self.item('idle', 'i', '2026-10-24T04:40:00+00:00'),
               self.item('old', 'x', '2026-10-24T01:30:00+00:00')]
        seen = []
        with mock.patch.object(recent, 'sessions', lambda c, ws, foreign=False: far if foreign else own), \
             mock.patch.object(recent, 'crossed', lambda x, ws: seen.append(x['session']) or x['session'] != 'idle'):
            got = [x['session'] for x in recent.candidates(None, 'mh', n=3)]
        self.assertEqual(got, ['o0', 'new', 'o1', 'o2', 'o3', 'o4'])
        self.assertNotIn('old', seen)                                            # 比第 n+1 条还旧的不读原始记录
        far.append(dict(self.item('me', 'm', '2026-10-24T04:50:00+00:00'), cwd='/home/u/.memory-harness/self'))
        with mock.patch.object(recent, 'sessions', lambda c, ws, foreign=False: far if foreign else own), \
             mock.patch.object(recent, 'crossed', lambda x, ws: True):
            self.assertNotIn('me', [x['session'] for x in recent.candidates(None, 'mh', n=3)])   # self 的会话只在 self 那一节列
        x = dict(self.item('new', 'n', '2026-10-24T04:30:00+00:00'), cwd='/nowhere/other', ws='mh')
        with mock.patch.object(recent, 'workspace', lambda p: 'other'):
            self.assertIn('Claude Code（在 other 开的） · ', recent.line(x, 'L7:T1'))

    def test_dirty_sources(self):
        """没提交的改动归给改动时刻之前最后碰过它的会话；碰过文件本身的优先于只碰过目录的；都没碰过的另列（2026-10-26）。"""
        import os, tempfile
        from pathlib import Path
        from unittest import mock
        from . import recent
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            (repo / "a.md").write_text("x"); (repo / "b.md").write_text("x"); (repo / "c.md").write_text("x")
            t = 1793000000
            for f in ("a.md", "b.md", "c.md"):
                os.utime(repo / f, (t, t))
            iso = lambda dt: __import__("mh.engram.observe.written_files", fromlist=["_t"])._t(dt * 1000)
            ses = [{"source": "claude", "session": "s-here", "file": "f1", "cwd": d, "title": "这里"},
                   {"source": "claude", "session": "s-other", "file": "f2", "cwd": "/x/other", "title": "那边"}]
            touch = {"f1": {d: [iso(t - 10)], str(repo / "b.md"): [iso(t + 3600)]},         # 只碰过目录；碰 b 在改动之后
                     "f2": {str(repo / "a.md"): [iso(t - 100)], str(repo / "b.md"): [iso(t - 50), iso(t + 7200)]}}   # 先改、后 git diff 看（2026-11-07）
            with mock.patch.object(recent, "active", lambda c, since: ses), mock.patch.object(recent, "handle", lambda c, x: "L1:T1"), \
                 mock.patch.object(recent, "workspace", lambda p: "mh" if p == d else "other"), \
                 mock.patch("mh.engram.observe.written_files.touch_times", lambda s, f, c=None: touch[f]):
                got = recent.dirty_sources(None, repo, ["a.md", "b.md", "c.md"], "mh")
        self.assertEqual(len(got), 2)
        self.assertTrue(got[0].startswith("- a.md、b.md：Claude Code（在 other 开的）「那边」（L1:T1）"))
        self.assertEqual(got[1], f"- c.md：近 {recent.DAYS} 天的会话都没{recent.TOUCHED}")   # 目录是仓库根本身：不算

    def test_reflex_section(self):
        """手写文件里的“## 反射”摘出来放近况最前，条目行不混进目录说明（2026-11-12）。"""
        import tempfile
        from pathlib import Path
        from unittest import mock
        from . import status
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "mh.md").write_text(
                "- 仓库：/nowhere\n\n## 反射\n\n说明行不收。\n\n- 发文件：scp 到 vps（L1:T1:S1）\n\n## 目录\n\n- design/：设计\n")
            with mock.patch.object(status, "SOURCES", Path(d)):
                cfg = status.source("mh")
        self.assertEqual(cfg["reflex"], ["- 发文件：scp 到 vps（L1:T1:S1）"])
        self.assertEqual(cfg["notes"], {"design/": "设计"})
        self.assertNotIn("发文件", str(cfg["notes"]))

    def test_services_behind(self):
        """常驻循环不重新加载代码：起来以后 mh/ 又有提交的服务列一行（方向探索第 4 轮，2026-11-15）。"""
        from unittest import mock
        from ...rhythm import register
        from . import status
        up = {"a": 100, "b": 300, "c": None}
        with mock.patch.object(register, "state", lambda n: "active"), mock.patch.object(register, "lines", lambda n, h: []), \
                mock.patch.object(register, "since", lambda n: up[n]), mock.patch.object(status, "_run", lambda a, cwd=None: "200 abc1234 11-14 21:18"):
            got = status._services(["a", "b", "c"], "/repo")
            self.assertEqual(len(got), 2)
            self.assertIn("- a 起来以后它常驻用着的代码又有提交（最新 abc1234，11-14 21:18）", got[1])   # b 比提交晚起、c 读不到时刻：不列
            self.assertEqual(len(status._services(["b"], "/repo")), 1)
            self.assertEqual(len(status._services(["a"])), 1)                                  # 不给仓库就不比
        seen = []                                                                              # 三个循环只比常驻那一层的文件

        def run(a, cwd=None):
            seen.append(tuple(a[a.index("--") + 1:]))
            return "200 abc1234 11-14 21:18"
        with mock.patch.object(register, "state", lambda n: "active"), mock.patch.object(register, "lines", lambda n, h: []), \
                mock.patch.object(register, "since", lambda n: 100), mock.patch.object(status, "_run", run):
            status._services(["memory-harness-form", "memory-harness-mcp"], "/repo")
        self.assertEqual(seen, [status.RESIDENT["memory-harness-form"], ("mh",)])

    def test_services_on_clients(self):
        """本机没装的服务经 ssh 去客户端看（2026-11-26）：那台的行标上机器名；哪台都没装的报 not-found；取不回来的标一行。"""
        from unittest import mock
        from ...rhythm import register
        from . import status
        here = {"a": "active"}
        with mock.patch.object(register, "state", lambda n: here.get(n, "not-found")), mock.patch.object(register, "lines", lambda n, h: []):
            got = status.services(["a", "b", "c"], clients={"box": "/home/u"},
                                  ssh=lambda h, n: {"found": ["b"], "lines": ["- b 在跑，近 6 小时没有出错"]})
            self.assertEqual(got, ["- a 在跑，近 6 小时没有出错", "- box：b 在跑，近 6 小时没有出错", "- c：not-found"])

            def down(h, n):
                raise RuntimeError("ssh: connect to host box: No route to host")
            got = status.services(["a", "b"], clients={"box": "/home/u"}, ssh=down)
            self.assertIn("- box 上的服务看不到：ssh: connect to host box: No route to host", got)
            self.assertEqual(status.services(["a", "b"], clients={}), ["- a 在跑，近 6 小时没有出错", "- b：not-found"])

    def test_host_given_section_keeps_sources(self):
        from . import status
        part = "### 没提交的改动\n- 2 个文件：a、b\n  - a：Claude Code「x」（L1:T1）10-26 15:18 最后碰过"
        self.assertEqual(status._given(part, ("没提交的改动",)), "### 没提交的改动\n- a：Claude Code「x」（L1:T1）10-26 15:18 最后碰过")
        self.assertIsNone(status._given("### 没提交的改动\n- 没有", ("没提交的改动",)))
        self.assertEqual(status._given("### 服务\n- 在跑", ("没提交的改动",)), "### 服务\n- 在跑")

    def test_drop_self_and_cut(self):
        from . import recent
        body = '\n'.join(f'- 10-24 0{i}:00 · Claude Code · 事{i}（1 轮，claude:s{i}，还没整理）\n  - 你最后说：好 <!-- claude:s{i} -->'
                         for i in range(4))
        text = '## 项目现状\n\n### 服务\n- 在跑\n\n' + recent.TITLE + '\n' + body
        got = recent.drop_self(text, 'claude', 's0')
        self.assertNotIn('事0', got)
        self.assertEqual(got.count('\n- 10-24'), recent.N)
        self.assertNotIn('<!--', got)
        self.assertIn('### 服务\n- 在跑', got)
        self.assertEqual(recent.drop_self('没有这一节', 'claude', 's0'), '没有这一节')


class BootTest(unittest.TestCase):
    """手记的几处程序生成：检查只推变了的、环境段。"""

    def test_check_only_changes(self):
        from datetime import datetime
        from .status import changed
        now = "检查了 10 份原文\n- 指向按要求删掉的（条数）：10\n- observe：待观测（还没预览）：28（例：x）\n- 记下的引用未命中（event，条数）：80"
        before = "检查了 9 份原文\n- 指向按要求删掉的（条数）：10\n- observe：待观测（还没预览）：3（例：y）\n- 记下的引用未命中（event，条数）：79"
        at = datetime(2026, 10, 24, 17, 4)
        self.assertEqual(changed(now, (at, before)), ["- 记下的引用未命中（event，条数）：80（上次：79）"])
        self.assertEqual(changed(before, (at, before)), ["- 和上一次（10-24 17:04）比没有变化"])
        self.assertEqual(len(changed(now, None)), 4)                    # 没有上一次：全推
        self.assertIn("（新出现）", changed(now + "\n- 新的一类（条数）：1", (at, now))[0])

    def test_check_reports_disappeared_count_once(self):
        from datetime import datetime
        from .status import changed
        at = datetime(2026, 12, 2, 17)
        now = "检查了 10 份原文\n- 指向按要求删掉的（条数）：121"
        key = "- form：交给 form 的 E 还没被读过（条数）"
        before = now + "\n" + key + "：3（例：一）\n- observe：待观测（还没预览）：2"
        self.assertEqual(changed(now, (at, before)), [key + "：0（上次：3）"])
        self.assertIn("没有变化", changed(now, (at, now))[0])
        self.assertEqual(changed("自定义检查", (at, "- 指标：3")), ["- 指标：本次未列出（上次：3）"])

    def test_check_uses_running_python_and_reports_failure_and_recovery(self):
        import sys
        from . import status
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = {"check": "python3 -m mh check --brief", "repo": root}
            package = root / "mh"
            package.mkdir()
            (package / "__init__.py").touch()
            main = package / "__main__.py"
            main.write_text("import sys\nprint('started')\nprint('final error', file=sys.stderr)\nsys.exit(3)")
            with patch.object(status, "source", return_value=cfg), patch.dict(os.environ, {"PATH": ""}):
                status.run_check("w", root)
                _, failed = status._read_stamped(root / "w.check")
                self.assertIn("退出码 3", failed)
                self.assertIn("final error", failed)
                self.assertIn("started", failed)
                self.assertEqual(status.changed(failed, (None, failed)), ["- " + failed.splitlines()[0]])
                main.write_text("import sys\nprint(sys.executable)")
                status.run_check("w", root)
                _, ok = status._read_stamped(root / "w.check")
                prev = status._read_stamped(root / "w.check.prev")
                self.assertEqual(status.changed(ok, prev), ["- 检查已恢复", sys.executable])
                cfg["check"] = "exit 4"
                status.run_check("w", root)
                self.assertIn("退出码 4", (root / "w.check").read_text())
            with patch.object(status, "source", return_value=cfg), \
                    patch.object(status.subprocess, "run", side_effect=subprocess.TimeoutExpired("x", 300)):
                status.run_check("w", root)
            _, timed_out = status._read_stamped(root / "w.check")
            self.assertIn("超过", status.changed(timed_out, (None, failed))[0])
            self.assertTrue(status.check_problem("（没有输出，退出码 1：Traceback）"))
            self.assertFalse(status.check_problem("（没有输出，退出码 0：）"))

    def test_environment(self):
        from datetime import datetime
        from . import environment
        got = environment("claude", "compact", "claude-opus-5-5", now=datetime(2026, 10, 24, 17, 40))
        self.assertEqual(got, "## 环境\n\n2026-10-24 17:40 Sat | Claude Code | claude-opus-5-5 | compact")
        self.assertEqual(environment("dsh", now=datetime(2026, 10, 24, 17, 40)), "## 环境\n\n2026-10-24 17:40 Sat | dsh")


class HopTest(unittest.TestCase):
    """往外一跳（影子）：不连库，用手搭的边。"""

    def setUp(self):
        k = lambda i, entry, line: {"h": f"L1:T{entry}:S{i}", "entry": entry, "line": line}
        keys = {("s", 1): k(1, 1, "L1"), ("s", 2): k(2, 1, "L1"), ("s", 3): k(3, 2, "L1"), ("s", 4): k(4, 3, "L1"),
                ("s", 5): k(5, 9, "L9")}
        self.data = {"idx": SimpleNamespace(k=keys),
                     "hop": {"src": {100: [("s", 1), ("s", 2), ("s", 5)]},
                             "line": {"L1": {1: [("s", 1), ("s", 2)], 2: [("s", 3)], 3: [("s", 4)]}}}}

    def test_source_first_then_line_and_never_literal_hits(self):
        got = a.hop(self.data, [("s", 1)], {("s", 4): 2, ("s", 3): 1}, set())
        self.assertEqual([(x["h"], x["edge"]) for x in got],
                         [("L1:T1:S2", "同源"), ("L1:T9:S5", "同源"), ("L1:T2:S3", "同线异题"), ("L1:T3:S4", "同线异题")])
        self.assertTrue(all(x["from"] == "L1:T1:S1" for x in got))
        self.assertNotIn("L1:T1:S1", [x["h"] for x in got])         # 字面命中的起点自己不列

    def test_skip_seen_and_no_seed_edges(self):
        got = a.hop(self.data, [("s", 1), ("s", 2)], {}, {("s", 5), ("s", 3)})
        self.assertEqual([x["h"] for x in got], ["L1:T3:S4"])      # 已出现过的不列；字面命中的两条也不列
        self.assertEqual(a.hop(self.data, [("s", 5)], {}, {("s", 1), ("s", 2)}), [])


class CluesTest(unittest.TestCase):
    """线索按话题归并：用户看的和模型看的是同一份。"""

    def setUp(self):
        mk = lambda t, i, name, text: {"h": f"L1:T{t}:S{i}", "name": name, "text": text, "anchor": "2026-10-2%d" % t}
        self.idx = SimpleNamespace(k={("s", 1): mk(1, 1, "甲话题", "配色方案定了"), ("s", 2): mk(1, 2, "甲话题", "配色再调"),
                                      ("s", 3): mk(2, 1, "乙话题", "另一个配色"), ("s", 4): mk(3, 1, "乙话题", "同名但是另一个话题")})

    def test_by_topic_orders_by_rank_and_keeps_same_name_apart(self):
        tops = a.by_topic(self.idx, [("s", 3), ("s", 1), ("s", 4), ("s", 2)])
        self.assertEqual({h: len(ks) for h, ks in tops.items()}, {"L1:T2": 1, "L1:T1": 2, "L1:T3": 1})
        self.assertEqual(list(tops), ["L1:T2", "L1:T1", "L1:T3"])
        with patch.object(a, "SHOW_MAX", 2):
            self.assertEqual(list(a.by_topic(self.idx, [("s", 3), ("s", 1), ("s", 4)])), ["L1:T2", "L1:T1"])

    def test_clues_and_shown_share_rows(self):
        rows = a.topic_rows(self.idx, [("s", 1), ("s", 2), ("s", 3)], ["配色"])
        self.assertEqual([(r["h"], r["date"], r["name"], r["n"]) for r in rows],
                         [("L1:T1", "10-21", "甲话题", 2), ("L1:T2", "10-22", "乙话题", 1)])
        model, user = a.clues(rows), a.shown_text(rows, False)
        self.assertTrue(model.startswith(f"<memory-harness>\n[Souhatsu]\n- L1:T1 · 10-21 · 甲话题 · 2：（{rows[0]['s']}）配色方案定了"))  # 和其他注入同一个标签，第一行说明是联想，命中只写数字
        self.assertTrue(model.endswith("\n</memory-harness>"))                               # 末尾不写用法提示
        self.assertNotIn("relive", model)
        self.assertEqual(model.count("\n- "), 2)
        self.assertRegex(rows[0]["s"], r"^L1:T1:S\d+$")                                    # 片段带陈述句柄，一次 relive 直达（10-30）
        self.assertTrue(user.startswith(f"[Souhatsu] 只记录，未推送\n1> 甲话题 · L1:T1 · 10-21 · 2\n   （{rows[0]['s']}）配色方案定了"))
        for r in rows:                                                                       # 同一份内容，两种排版
            self.assertTrue(all(x in model and x in user for x in (r["h"], r["s"], r["date"], r["name"], r["head"])))
        self.assertTrue(a.shown_text(rows, True).startswith("[Souhatsu]\n1> "))

    def test_self_rows_marked(self):
        """self 来的话题：联想的两种排版都在日期后面标“自语”，别处的不标。"""
        rows = a.topic_rows(self.idx, [("s", 1), ("s", 3)], ["配色"])
        rows[0]["alone"] = True
        model, user = a.clues(rows), a.shown_text(rows, True)
        self.assertIn(f"- L1:T1 · 10-21 自语 · 甲话题 · 1：", model)
        self.assertIn("1> 甲话题 · L1:T1 · 10-21 自语 · 1", user)
        self.assertEqual(model.count("自语") + user.count("自语"), 2)

    def test_shown_keys_follow_topics(self):
        self.assertEqual(a.shown_keys(self.idx, [("s", 1), ("s", 3), ("s", 2)]), [("s", 1), ("s", 3)])   # 每个话题开头那条，和显示一致
        with patch.object(a, "SHOW_MAX", 1):
            self.assertEqual(a.shown_keys(self.idx, [("s", 3), ("s", 1)]), [("s", 3)])

    def test_fit_by_count(self):
        """送达的片段（10-30）：按实际送出的条数分总字数；放得下给整条，放不下在 ±10% 里找句末截断，找不到截在上限。"""
        short = "整条放得下。"
        self.assertEqual(a._fit(short, [], 100), short)
        self.assertEqual(a._fit("甲" * 108, [], 100), "甲" * 108)                         # 超出不到 10%：整条
        text = "甲" * 95 + "。" + "乙" * 200
        self.assertEqual(a._fit(text, [], 100), "甲" * 95 + "。")                          # 句末在范围里：截在句末
        self.assertEqual(a._fit("甲" * 300, [], 100), "甲" * 100 + "……")                   # 没有句末：截在上限
        got = a._fit("乙" * 250 + "配色" + "丙" * 200, ["配色"], 100)                      # 命中词在后面放不下：从它前面一点起
        self.assertTrue(got.startswith("……") and "配色" in got)
        rows = a.topic_rows(self.idx, [("s", 1), ("s", 2), ("s", 3)], ["配色"], keep=1, budget={1: 300, 2: 400, 3: 500})
        self.assertEqual(len(rows), 1)

    def test_around_no_punctuation_before_ellipsis(self):
        text = "前面一段话，" + "甲" * 5 + "配色" + "，这里是后面比较长的一段内容，到这里还没有完，" + "乙" * 40
        got = a._around(text, ["配色"], before=3, width=14)
        self.assertTrue(got.startswith("……") and got.endswith("……"))
        self.assertNotRegex(got, r"[，。；、：,.;:]……$")


class DenseTest(unittest.TestCase):
    """向量一路（2026-11-02）：交替合并；候选去掉这段对话出现过的、在上下文里的、同一段会话自己写出的；用不了是 None。"""

    def setUp(self):
        mk = lambda t, i, sess, text: {"h": f"L1:T{t}:S{i}", "name": "甲", "text": text, "anchor": "", "entry": f"T{t}",
                                       "session": f"('dsh', '{sess}')"}
        self.idx = SimpleNamespace(k={("s", 1): mk(1, 1, "a", "配色方案定了"), ("s", 2): mk(2, 1, "b", "本段会话写的"),
                                      ("s", 3): mk(3, 1, "a", "已经出现过"), ("s", 4): mk(4, 1, "a", "上下文里原样有这句话呢")})

    def test_alternate(self):
        self.assertEqual(a.alternate([1, 2, 3], [2, 4]), [1, 2, 4, 3])
        self.assertEqual(a.alternate([], [5, 6]), [5, 6])

    def test_dense_filters(self):
        from ..pull import vector
        hits = [("s:1", 0.7), ("s:2", 0.69), ("s:3", 0.68), ("s:4", 0.67), ("s:99", 0.66), ("n:T1", 0.6)]
        nc = a._norm("上下文里原样有这句话呢")
        grams = {nc[i:i + a.COVER_N] for i in range(len(nc) - a.COVER_N + 1)}
        with patch.object(vector, "search", lambda conn, q, k: hits):
            got = a.dense(None, self.idx, "配色", "b", {("s", 3)}, grams)
        self.assertEqual(got, [(("s", 1), 0.7)])
        with patch.object(vector, "search", lambda conn, q, k: None):
            self.assertIsNone(a.dense(None, self.idx, "配色", "b", set(), set()))

    def test_subject(self):
        import sqlite3
        c = sqlite3.connect(":memory:")
        c.execute("CREATE TABLE session_detail(session TEXT, title TEXT)")
        c.execute("INSERT INTO session_detail VALUES('x', '提升QQ对话积极性')")
        self.assertEqual(a.subject(c, "x", "改了 mh/reply/__init__.py 和 design/reply/设计.md"), "提升QQ对话积极性｜设计.md __init__.py")
        self.assertEqual(a.subject(c, "y", ""), "")


class SwitchTest(unittest.TestCase):
    """联想开关：整句命令、按会话最后一次说了算、拦法；关了以后联想不做、“查不到的词”照旧。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name) / 'switch.jsonl'

    def test_command_must_be_the_whole_message(self):
        from .switch import command
        self.assertEqual((command('/no-souhatsu'), command(' $do-souhatsu \n'), command('/do-souhatsu')), ('off', 'on', 'on'))
        self.assertIsNone(command('先 /no-souhatsu 一下'))
        self.assertIsNone(command('/no-souhatsu 现在'))
        self.assertIsNone(command(None))

    def test_last_one_wins_per_session(self):
        from .switch import record, state
        self.assertEqual(state('a', self.log), 'on')                   # 没有记录：开
        record('off', 'claude', 'a', '/no-souhatsu', self.log)
        record('off', 'claude', 'b', '/no-souhatsu', self.log)
        record('on', 'claude', 'b', '/do-souhatsu', self.log)
        self.assertEqual((state('a', self.log), state('b', self.log), state('c', self.log)), ('off', 'on', 'on'))
        self.assertEqual(state('', self.log), 'on')                    # 没有会话号：开

    def test_handle_blocks_by_host(self):
        import io
        from .switch import handle, state
        out, err = io.StringIO(), io.StringIO()
        d = {'prompt': '/no-souhatsu', 'session_id': 's1'}
        self.assertEqual(handle(d, 'claude', out, err, self.log), 0)
        got = json.loads(out.getvalue())
        self.assertEqual(got['decision'], 'block')
        self.assertIn('/do-souhatsu', got['reason'])
        self.assertEqual(state('s1', self.log), 'off')
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(handle({'prompt': '$do-souhatsu', 'session_id': 's1'}, 'codex', out, err, self.log), 2)
        self.assertEqual(out.getvalue(), '')
        self.assertIn('联想', err.getvalue())
        self.assertEqual(state('s1', self.log), 'on')
        self.assertIsNone(handle({'prompt': '随便说句话', 'session_id': 's1'}, 'claude', out, err, self.log))

    def test_install_links_commands(self):
        """2026-11-14 命令文件搬到 mh/skills/：装的是新位置；指向旧位置的链接就地换掉，不并存。"""
        from .switch import SKILL, install
        home = Path(self.tmp.name) / 'home'
        (home / '.claude/commands').mkdir(parents=True)
        (home / '.claude/commands/no-souhatsu.md').symlink_to('/r/mh/synapse/push/switch/claude/no-souhatsu.md')
        (home / '.codex/skills').mkdir(parents=True)
        self.assertEqual(len(install(home)), 6)                        # 默认只列，不动宿主
        self.assertFalse((home / '.codex/skills/no-souhatsu').is_symlink())
        install(home, apply=True)
        self.assertEqual(os.readlink(home / '.claude/commands/no-souhatsu.md'),
                         str(SKILL / 'no-souhatsu/claude/no-souhatsu.md'))
        self.assertEqual(os.readlink(home / '.codex/skills/do-souhatsu'),
                         str(SKILL / 'do-souhatsu/codex/do-souhatsu'))
        self.assertEqual(os.readlink(home / '.gemini/config/skills/do-souhatsu'),
                         str(SKILL / 'do-souhatsu/codex/do-souhatsu'))
        self.assertEqual(install(home, apply=True), [])

    def test_off_skips_souhatsu_but_keeps_missing_words(self):
        from . import switch
        conn = st.connect(Path(self.tmp.name) / 'test.db')
        self.addCleanup(conn.close)
        switch.record('off', 'claude', 's', '/no-souhatsu', self.log)
        for target, value in (
            ('mh.synapse.push.pos.tag', lambda texts: [[(w, 'nz', 0, 0) for w in texts[0].split()]]),
            ('mh.synapse.push.associate.cached', lambda c: {'idx': SimpleNamespace(k={}), 'stmts': '', 'nodes': ''}),
            ('mh.synapse.push.switch.LOG', self.log),
            ('mh.synapse.push.associate.spans', lambda *args: self.fail('关了不该再找词段')),
        ):
            self.enterContext(patch(target, value))
        got = a.associate(conn, 'OpenClaw', session='s')
        self.assertIn('OpenClaw', got[0])                              # 查不到的词照旧
        q = json.loads(conn.execute('SELECT query FROM use_detail ORDER BY occurrence DESC LIMIT 1').fetchone()[0])
        self.assertEqual(q['associate']['skip'], '已关闭')



class MissingNamesTest(unittest.TestCase):
    """查不到的词：夹着标点、空格的词拆开看；词典词头里的叫法不列（项目自己起的名字，词典里查得到）。"""

    def test_split_punctuation_and_skip_glossary(self):
        from ...engram.form import glossary
        data = {"stmts": "", "nodes": "", "common": set()}
        toks = [("Souhatsu] · Yorimichi", "nz", 0, "SBV"), ("新服务", "nz", 0, "SBV")]
        text = "[Souhatsu] · Yorimichi 2 新服务"
        entries = [{"full": "souhatsu", "names": ["souhatsu"], "head": ""}, {"full": "yorimichi", "names": ["yorimichi"], "head": ""}]
        with patch.object(glossary, "entries", return_value=[]):
            self.assertEqual(a.missing(data, toks, text, lambda w: {}), ["Souhatsu", "Yorimichi", "新服务"])   # 拆开，不带标点
        with patch.object(glossary, "entries", return_value=entries):
            self.assertEqual(a.missing(data, toks, text, lambda w: {}), ["新服务"])                          # 词典里有的不列（不分大小写）
        with tempfile.TemporaryDirectory() as d:                 # 按当前工作区读词典（11-19；GPT 验收查出漏接）
            g = Path(d) / "docs" / "词典.md"
            g.parent.mkdir()
            g.write_text("**新服务 / Xpedition**\n- 指代：x。\n")
            from ...engram import store as st
            with patch.dict(st.WORKSPACE_DIRS, {d: "ext-ws"}):
                self.assertEqual(a.missing(data, toks, text, lambda w: {}, ws="ext-ws"), ["Souhatsu", "Yorimichi"])


class YorimichiTest(unittest.TestCase):
    """yorimichi：按会话最后一次说了算，默认 1；0 不送达，1–3 按条数截；给用户看的标题带上它。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name) / 'yorimichi.jsonl'

    def test_last_one_wins_default_one(self):
        from . import yorimichi as y
        self.assertEqual(y.state('s', self.log)['width'], 1)                             # 没说过：给 1 条（用户 2026-11-02，之前是 0）
        self.assertNotIn('time', y.state('s', self.log))                                 # 默认值不算判过：第 3 句照旧提醒
        y.record('s', 2, '在闲聊', log=self.log)
        y.record('t', 0, log=self.log)
        self.assertEqual(y.state('s', self.log)['width'], 2)
        y.record('s', 0, log=self.log)
        self.assertEqual(y.state('s', self.log)['width'], 0)
        self.assertEqual(y.state('', self.log)['width'], 0)

    def test_bad_args(self):
        from . import yorimichi as y
        for args in (('s', 4), ('s', -1), ('s', 'open'), ('s', None), ('', 1)):
            with self.assertRaises(ValueError):
                y.record(*args, log=self.log)
        with patch.object(a, 'DELIVER', {'专名'}):
            self.assertEqual(y.record('s', '1', log=self.log), '记下了：Yorimichi 1。')

    def test_record_tells_the_truth(self):
        """记下以后回给“我”实情（2026-10-30）：送达关着就说只记下判断；用户关了联想先说这个。"""
        from . import switch, yorimichi as y
        slog = Path(self.tmp.name) / 'switch.jsonl'
        with patch.object(switch, 'LOG', slog), patch.object(a, 'DELIVER', set()):
            self.assertIn('送达现在关着', y.record('s', 2, log=self.log))
            switch.record('off', 'claude', 's', '/no-souhatsu', slog)
            got = y.record('s', 2, log=self.log)
            self.assertIn('/no-souhatsu', got)
            self.assertNotIn('送达', got)

    def test_nudge_once(self):
        """一直没判过 yorimichi 的对话，第 NUDGE_AT 句用户的话提醒一次；命令、宿主注入不算句数；判过（哪怕 0）就不提醒。"""
        from . import switch, yorimichi as y
        conn = st.connect(Path(self.tmp.name) / 'test.db')
        self.addCleanup(conn.close)
        for target, value in (
            ('mh.synapse.push.pos.tag', lambda texts: [[(w, 'nz', 0, 0) for w in texts[0].split()]]),
            ('mh.synapse.push.associate.cached', lambda c: {'idx': SimpleNamespace(k={}), 'stmts': '', 'nodes': ''}),
            ('mh.synapse.push.associate.missing', lambda *args, **kw: []),
            ('mh.synapse.push.switch.LOG', Path(self.tmp.name) / 'switch.jsonl'),
            ('mh.synapse.push.yorimichi.LOG', self.log),
            ('mh.synapse.push.associate.spans', lambda *args: ([], {}, {'level': None}, {})),
            ('mh.synapse.push.associate.listed', lambda *args: {}),
        ):
            self.enterContext(patch(target, value))
        say = lambda session, text='随便 说说': a.associate(conn, text, session=session)
        self.assertEqual((say('s'), say('s', '/model')), (None, None))
        got = say('s')                                                    # 第 3 句（/model 不算）还没到
        self.assertIsNone(got)
        got = say('s')
        self.assertIn('yorimichi', got[0])
        self.assertIn('提醒', got[1])
        self.assertIsNone(say('s'))                                       # 只提醒一次
        y.record('t', 0, log=self.log)                                    # 判过 0 的不提醒
        self.assertEqual([say('t') for _ in range(4)], [None] * 4)
        with patch('mh.synapse.push.pos.tag', lambda texts: None):        # 词性未就绪：提醒用不到分词，照样给
            got = [say('u') for _ in range(3)]
        self.assertEqual(got[:2], [None, None])
        self.assertIn('yorimichi', got[2][0])

    def test_header_shows_yorimichi(self):
        rows = [{"h": "L1:T1", "s": "L1:T1:S1", "date": "10-21", "name": "甲", "n": 1, "head": "x"}]
        self.assertTrue(a.shown_text(rows, False, 'Yorimichi 0').startswith('[Souhatsu] 只记录，未推送 · Yorimichi 0\n1> '))
        self.assertTrue(a.shown_text(rows, True, 'Yorimichi 2').startswith('[Souhatsu] · Yorimichi 2\n'))

    def test_mcp_tool_records(self):
        import os
        from ..pull import mcp
        from . import yorimichi as y
        with patch.object(y, 'LOG', self.log), patch.dict('os.environ', {}, clear=False):
            os.environ.pop('CLAUDE_CODE_SESSION_ID', None)
            self.assertIn('Yorimichi 3', mcp.call(None, 'yorimichi', {'width': 3, 'why': '轻松讨论', 'session': 's'}))
            self.assertEqual(y.state('s')['why'], '轻松讨论')
            self.assertIn('Yorimichi 0', mcp.call(None, 'yorimichi', {'width': 0, 'session': 's'}))      # 0 不算没给
            with self.assertRaises(ValueError):
                mcp.call(None, 'yorimichi', {'width': 9, 'session': 's'})

if __name__ == '__main__':
    unittest.main()


class RunbookTest(unittest.TestCase):
    """runbook 跟上（2026-10-29）：程序认出落后之处；更新稿写进数据目录，runbook 一改就不再提示。"""

    def setUp(self):
        import subprocess
        from pathlib import Path
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        self.home = Path(self.tmp.name) / "status"
        self.repo.mkdir()
        self.git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=self.repo,
                                             capture_output=True, text=True, check=True)
        self.git("init", "-q")
        self.git("config", "--local", "--replace-all", "user.name", "t")
        self.git("config", "--local", "--replace-all", "user.email", "t@t")
        (self.repo / "runbook.md").write_text("# runbook\n\n- [x] A1 做完了\n- [ ] B2 还在做\n- [ ] C3 " + "长" * 1600 + "\n")
        self.git("add", "."), self.git("commit", "-qm", "runbook")

    def tearDown(self):
        self.tmp.cleanup()

    def commit(self, msg):
        (self.repo / "x.txt").write_text(msg)
        self.git("add", "."), self.git("commit", "-qm", msg)

    def test_behind(self):
        from . import runbook
        self.commit("form：B2 的第一步、A1 的尾巴")
        got = "\n".join(runbook.behind(self.repo, "runbook.md"))
        self.assertIn("打了勾还留着：A1", got)
        self.assertIn("之后 1 次提交提到了 B2", got)          # 勾过的 A1 不算
        self.assertIn("经过写长了：C3", got)
        self.assertNotIn("B2（", got)

    def test_long_counts_sub_items(self):
        from . import runbook
        (self.repo / "runbook.md").write_text("- [ ] E5 头\n" + "  - 经过\n" * 300 + "- [ ] F6 短\n")
        self.git("commit", "-qam", "长")
        got = "\n".join(runbook.behind(self.repo, "runbook.md"))
        self.assertIn("经过写长了：E5", got)
        self.assertNotIn("F6", got)

    def test_waiting_for_user_ages(self):
        from datetime import datetime, timedelta, timezone
        from . import runbook
        name = runbook.USER_NAME
        (self.repo / "runbook.md").write_text(f"- [ ] D4 样例等{name}看\n")
        self.git("commit", "-qam", "等")
        later = datetime.now(timezone.utc) + timedelta(days=runbook.WAIT_DAYS)
        self.assertIn("D4（3 天）", "\n".join(runbook.behind(self.repo, "runbook.md", now=later)))
        self.assertEqual(runbook.behind(self.repo, "runbook.md"), [])

    def test_draft_pending_until_runbook_changes(self):
        from . import runbook
        calls = []
        model = lambda p: calls.append(p) or ("- B2：剩改成……（依据：abc）", {"model": "fake"})
        self.assertTrue(runbook.draft("ws", self.repo, "runbook.md", model, home=self.home))
        self.assertIn("A1 做完了", calls[0])                                    # 材料里有 runbook 全文
        self.assertFalse(runbook.draft("ws", self.repo, "runbook.md", model, home=self.home))   # 没变就不再调
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(list((self.home / "runbook-drafts").glob("ws-*.md"))), 1)       # 每份留底（2026-11-07）
        self.assertIn("没处理的更新稿（1 处）", "\n".join(runbook.section("ws", self.repo, "runbook.md", self.home)))
        (self.repo / "runbook.md").write_text("# runbook\n\n- [ ] B2 还在做\n")
        self.assertEqual(runbook.section("ws", self.repo, "runbook.md", self.home), [])   # 改过 = 处理过

    def test_commits_without_ids_not_shown(self):
        from . import runbook
        self.commit("synapse：修一个小问题")
        self.assertNotIn("提交", "\n".join(runbook.behind(self.repo, "runbook.md")))

    def test_auto_updates_only_supported_facts_and_completion(self):
        from . import runbook
        path = self.repo / "runbook.md"
        self.commit("B2：首批已上线")
        fact = self.git("rev-parse", "--short", "HEAD").stdout.strip()
        self.commit("C3 已完成")
        done = self.git("rev-parse", "--short", "HEAD").stdout.strip()
        self.commit("B2 完成第二步")
        partial = self.git("rev-parse", "--short", "HEAD").stdout.strip()
        (self.repo / "x.txt").write_text("现场改动")
        output = (f"- [事实] B2 首批已上线（依据：{fact}）\n"
                  f"- [事实] B2 全部已上线（依据：{fact}）\n"
                  f"- [完结] B2 完成第二步（依据：{partial}）\n"
                  f"- [完结] C3 已完成（依据：{done}）")
        self.assertTrue(runbook.draft("ws", self.repo, "runbook.md", lambda p: (output, {}), self.home, auto=True))
        self.assertIn(f"- [ ] B2 还在做\n  - 首批已上线（{fact}）", path.read_text())
        self.assertIn("- [x] C3 ", path.read_text())
        self.assertNotIn("全部已上线", path.read_text())
        self.assertEqual("runbook.md", self.git("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").stdout.strip())
        self.assertEqual("现场改动", (self.repo / "x.txt").read_text())
        pending = runbook.pending("ws", self.repo, "runbook.md", self.home).read_text()
        self.assertIn("完成第二步", pending)
        self.assertNotIn("C3 已完成", pending)
        self.assertFalse(runbook.draft("ws", self.repo, "runbook.md", lambda p: self.fail(p), self.home, auto=True))

    def test_auto_stale_draft_keeps_edit_and_retries_evidence(self):
        from . import runbook
        path = self.repo / "runbook.md"
        before = path.read_text()
        self.commit("B2：首批已上线")
        sha = self.git("rev-parse", "--short", "HEAD").stdout.strip()
        proposal = f"- [事实] B2 首批已上线（依据：{sha}）"

        def changed(prompt):
            path.write_text(before + "\n现场加了一句\n")
            self.git("commit", "-qam", "现场更新")
            return proposal, {}

        self.assertTrue(runbook.draft("ws", self.repo, "runbook.md", changed, self.home, auto=True))
        self.assertEqual(before + "\n现场加了一句\n", path.read_text())
        self.assertTrue(runbook.draft("ws", self.repo, "runbook.md", lambda p: (proposal, {}), self.home, auto=True))
        self.assertIn(proposal.split("（", 1)[0].split("B2 ", 1)[1], path.read_text())

    def test_empty_draft_not_shown(self):
        from . import runbook
        runbook.draft("ws", self.repo, "runbook.md", lambda p: ("无", {}), home=self.home)
        self.assertNotIn("更新稿", "\n".join(runbook.section("ws", self.repo, "runbook.md", self.home)))

    def test_drift_between_design_and_runbook(self):
        from . import runbook
        d = self.repo / "design"
        (d / "global" / "cases").mkdir(parents=True), (d / "synapse").mkdir()
        (d / "global" / "runbook.md").write_text("- [ ] B2 还在做，见 [近况](../synapse/设计.md#近况)、[检索](../synapse/设计.md#检索)\n")
        (d / "synapse" / "设计.md").write_text("# Synapse\n\n### 近况（用户 2026-10-24）\n\n<a id=\"x-y\"></a>\n"
                                              "见 [x](#x-y)、[旧](#项目现状)、[没了](../gone.md)；runbook B2、runbook I3\n")
        (d / "global" / "cases" / "a.md").write_text("[旧](../../synapse/设计.md#项目现状) runbook A1\n")   # 历史不核
        got = "\n".join(runbook.behind(self.repo, "design/global/runbook.md"))
        self.assertIn("runbook.md → ../synapse/设计.md#检索", got)
        self.assertNotIn("#近况", got)                                   # 标题的前一段算对得上
        self.assertIn("synapse/设计.md → #项目现状", got)
        self.assertIn("synapse/设计.md → ../gone.md", got)
        self.assertNotIn("#x-y", got)                                    # <a id> 也算锚点
        self.assertIn("synapse/设计.md 的 I3", got)
        self.assertNotIn("B2；", got), self.assertNotIn("A1", got), self.assertNotIn("cases", got)

    def test_drift_finds_archived_tmp(self):
        """11-20 起 tmp 旧目录挪进 tmp/archive/<半月起始日>/，引用不改写：链接到那里找得到就算对得上。"""
        from . import runbook
        d = self.repo / "design"
        d.mkdir()
        (self.repo / "tmp" / "archive" / "2026-10-01" / "mpr").mkdir(parents=True)
        (self.repo / "tmp" / "archive" / "2026-10-01" / "mpr" / "r.md").write_text("# 报告\n")
        (d / "runbook.md").write_text("[报告](../tmp/mpr/r.md)、[没了](../tmp/gone/r.md)\n")
        got = "\n".join(runbook.drift(self.repo, "design/runbook.md", set()))
        self.assertNotIn("mpr", got)
        self.assertIn("../tmp/gone/r.md", got)

    def test_window_from_last_draft_not_last_runbook_edit(self):
        """11-05：写完稿后有一次提交没跟上 runbook，随后 runbook 又因别的事提交了；下一份稿仍要看到那次提交。"""
        from . import runbook
        model = lambda p: ("- B2：……（依据：abc）", {"model": "fake"})
        self.assertTrue(runbook.draft("ws", self.repo, "runbook.md", model, home=self.home))
        self.commit("Synapse v0.40：陈述行带日期")
        (self.repo / "runbook.md").write_text("# runbook\n\n- [ ] B2 还在做，别的事改了一句\n")
        self.git("commit", "-qam", "runbook D6：别的事")
        self.assertEqual(runbook.since(self.repo, "runbook.md")[1], [])          # 旧窗口：空，会跳过
        calls = []
        self.assertTrue(runbook.draft("ws", self.repo, "runbook.md", lambda p: calls.append(p) or model(p), home=self.home))
        self.assertIn("v0.40", calls[0])
        self.assertFalse(runbook.draft("ws", self.repo, "runbook.md", lambda p: 1 / 0, home=self.home))   # 稿之后没新提交

    def test_nothing_to_do_skips_model(self):
        from . import runbook
        (self.repo / "runbook.md").write_text("- [ ] B2 还在做\n")
        self.git("commit", "-qam", "清理")
        self.assertFalse(runbook.draft("ws", self.repo, "runbook.md", lambda p: 1 / 0, home=self.home))


class ShioriSectionTest(unittest.TestCase):
    def test_recent_lines_and_entry(self):
        """近况“手边备忘”（2026-11-29）：近 7 天夹的栞，已形成话题的带句柄，未形成的带宿主与会话短号；工具栏含 shiori。"""
        from ...engram.observe import shiori
        from . import entry, status
        self.assertIn("mcp__mh__shiori", entry(None, "/w", "claude"))
        self.assertIn("mcp_mh_shiori", entry(None, "/w", "agy"))
        rows = [{"time": "2026-11-28T05:05:00+00:00", "source": "claude", "session": "abcdef123456",
                 "workspace": "memory-harness", "why": "先记下收尾项", "handle": ""},
                {"time": "2026-11-29T05:05:00+00:00", "source": "agy", "session": "99998888",
                 "workspace": "memory-harness", "why": "默认保留七天", "handle": "L3:T5"}]
        with patch.object(shiori, "recent", lambda conn, ws: rows):
            got = status._shiori("memory-harness", conn=object())
            self.assertEqual(len(got), 2)
            self.assertIn("Claude Code（abcdef12） · 先记下收尾项", got[0])
            self.assertTrue(got[1].endswith("· 默认保留七天（L3:T5）"))
        with patch.object(shiori, "recent", lambda conn, ws: []):
            self.assertEqual(status._shiori("memory-harness", conn=object()), [])
        with patch.object(shiori, "recent", lambda conn, ws: 1 / 0):
            self.assertEqual(status._shiori("memory-harness", conn=object()), [])

    def test_fallback_reflex_and_shiori(self):
        """没有手写近况源的工作区（如 zeron、self）：照常送达环境级反射和手边备忘栞（2026-11-19 / 11-29）。"""
        from ...engram.observe import shiori
        from .. import reflex
        from . import render, status
        row = {"time": "2026-11-29T02:00:00+00:00", "source": "dsh", "session": "session-12345678abcd",
               "workspace": "self", "why": "要紧备忘", "handle": ""}
        with tempfile.TemporaryDirectory() as d:
            env_f = Path(d) / "env.md"
            env_f.write_text("## 反射\n\n- 发文件：scp 到 vps（L1:T1:S1）\n")
            with patch.object(reflex, "ENV", env_f), patch.object(shiori, "recent", lambda conn, ws: [row] if ws == "self" else []):
                fb_self = status.fallback("self", conn=object())
                self.assertIn("## 近况（self）", fb_self)
                self.assertIn("### 反射", fb_self)
                self.assertIn("- 发文件：scp 到 vps（L1:T1:S1）", fb_self)
                self.assertIn("### 手边备忘", fb_self)
                self.assertIn("dsh（12345678） · 要紧备忘", fb_self)
                fb_other = status.fallback("zeron", conn=object())
                self.assertIn("### 反射", fb_other)
                self.assertNotIn("### 手边备忘", fb_other)
                with patch.object(status, "read", lambda ws, **k: ""):
                    rendered = render("/home/u/.memory-harness/self", host="dsh", conn=object())
                    self.assertIn("### 反射", rendered)
                    self.assertIn("### 手边备忘", rendered)


class WorktreeStatusTest(unittest.TestCase):
    def test_dir_gone_is_marked(self):
        """worktree 目录删了但没 prune：状态里说目录已不在，不再当活的工作树（2026-11-13）。"""
        from . import status
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d, "repo")
            repo.mkdir()
            env = {"PATH": "/usr/bin:/bin", "HOME": d, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

            def git(*a):
                return subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True, env=env)

            git("init", "-q")
            (repo / "a").write_text("a")
            git("add", "a")
            git("commit", "-qm", "one")
            wt = Path(d, "wt")
            git("worktree", "add", "-q", "-b", "side", str(wt))
            self.assertTrue(any("side" in x for x in status._worktrees(repo)))
            shutil.rmtree(wt)
            got = status._worktrees(repo)
            self.assertTrue(any("目录已不在" in x for x in got), got)


class CacheOnlineTest(unittest.TestCase):
    """联想数据在线只读（2026-11-20）：签名对不上不在钩子里同步建，先用最近一份、后台起一个进程建。"""

    def setUp(self):
        import sqlite3
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = sqlite3.connect(Path(self.tmp.name) / "engram.db")
        for t in ("form_record(id INTEGER, kind TEXT)", "attachment(id INTEGER)", "session_entry(id INTEGER)"):
            self.conn.execute(f"CREATE TABLE {t}")
        self.addCleanup(self.conn.close)
        self.folder = Path(self.tmp.name) / "assoc-cache-engram"

    def test_miss_uses_latest_and_starts_one_build(self):
        import pickle
        with patch.object(a.subprocess, "Popen") as popen:
            self.assertIsNone(a.cached(self.conn))              # 一份都没有：这一轮不联想
            self.assertEqual(popen.call_count, 1)
            self.assertIsNone(a.cached(self.conn))              # 已经有一个在建：不再起
            self.assertEqual(popen.call_count, 1)
            self.assertEqual(Path(popen.call_args.kwargs["env"]["MH_DB"]).resolve(), (Path(self.tmp.name) / "engram.db").resolve())   # macOS 临时目录 /var → /private/var
            (self.folder / "old.pkl").write_bytes(pickle.dumps({"v": a.CACHE_V, "idx": "旧的"}))
            (self.folder / "older.pkl").write_bytes(pickle.dumps({"v": a.CACHE_V - 1, "idx": "格式不对"}))
            os.utime(self.folder / "older.pkl", (1, 1))
            self.assertEqual(a.cached(self.conn)["idx"], "旧的")
            (self.folder / "build.lock").unlink()
            os.utime(self.folder / "old.pkl", (1, 1))
            os.utime(self.folder / "older.pkl", None)           # 最新的一份格式不对：跳过，用下一份
            self.assertEqual(a.cached(self.conn)["idx"], "旧的")
            self.assertEqual(popen.call_count, 2)
