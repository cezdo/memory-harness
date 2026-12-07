"""节律的测试：文件锁只让一个实例跑；观察循环的一轮是“采集 → observe 跑一批”，形成循环的一轮是“form 跑一批”，
触发原因都记为定时。

python3 -m unittest mh.rhythm.test
"""
import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from . import _form_inputs, _requests_to, _rest, _touched, form_loop, lock, observe_loop, pick, tidy_once
from .. import rhythm
from ..engram import observe, store as st
from ..engram.observe.sources.turn import Session, Turn
from ..engram.store.instance import USER_NAME as U


class Source:
    def __init__(self, path, session, turns):
        self.path, self.session, self.turns = path, session, turns

    def files(self):
        return [self.path]

    def parse(self, path):
        return self.session, self.turns


class Model:
    model, platform, isolation = "fake-model", "fake", "fake-iso"

    def __init__(self, outputs):
        self.outputs = list(outputs)

    def __call__(self, prompt):
        return self.outputs.pop(0), {}


class RhythmTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_tidy_once(self):
        """整理循环：到了周期的任务才跑，上次跑的时刻记在状态文件里；一个任务出错不挡别的。"""
        ran = []

        def ok(conn, log):
            ran.append("ok")
            return "做了"

        def bad(conn, log):
            raise RuntimeError("坏了")
        tasks = [("快", "程序", 60, ok), ("坏", "程序", 60, bad), ("慢", "模型", 86400, ok)]
        state, log = self.dir / "tidy-state.json", io.StringIO()
        self.assertEqual(tidy_once(None, log=log, tasks=tasks, state=state, now=1000), ["快", "坏", "慢"])
        self.assertIn("[整理·坏] 出错", log.getvalue())
        self.assertEqual(tidy_once(None, log=log, tasks=tasks, state=state, now=1030), [])          # 都没到周期
        self.assertEqual(tidy_once(None, log=log, tasks=tasks, state=state, now=1070), ["快", "坏"])  # 一天一次的还没到
        self.assertEqual(ran, ["ok", "ok", "ok"])

    def test_tidy_outcome_survives_idle_round_and_recovers(self):
        path = self.dir / "tidy-state.json"
        path.write_text('{"任务": 900}')
        log = io.StringIO()
        def fail(conn, log):
            raise RuntimeError("暂时失败")
        tasks = [("任务", "程序", 60, fail)]
        self.assertEqual(tidy_once(None, log=log, tasks=tasks, state=path, now=1000), ["任务"])
        self.assertEqual(json.loads(path.read_text())["_results"]["任务"], {"at": 1000, "ok": False})
        before = path.read_bytes()
        self.assertEqual(tidy_once(None, log=log, tasks=tasks, state=path, now=1030), [])
        self.assertEqual(path.read_bytes(), before)
        tasks = [("任务", "程序", 60, lambda conn, log: "")]
        tidy_once(None, log=log, tasks=tasks, state=path, now=1060)
        self.assertEqual(json.loads(path.read_text())["_results"]["任务"], {"at": 1060, "ok": True})

    def test_tidy_clean_off_by_default(self):
        """自动清理空会话缺省关（用户 2026-12-03）：[observe].clean_empty_sessions 打开才删。"""
        from ..engram.observe import clean
        with patch.object(rhythm.instance, "CLEAN_EMPTY", False), patch.object(clean, "clean") as c:
            self.assertEqual(rhythm._clean(None, io.StringIO()), "")
            c.assert_not_called()
        with patch.object(rhythm.instance, "CLEAN_EMPTY", True), patch.object(clean, "clean", return_value=[]) as c:
            rhythm._clean(None, io.StringIO())
            c.assert_called_once()

    def test_tidy_vector_only_uses_default_database(self):
        from ..synapse import pull
        from ..synapse.pull import vector

        task = next(task for task in rhythm.TIDY if task[3] is rhythm._vector)
        default = self.dir / "engram.db"
        state, log = self.dir / "tidy-state.json", io.StringIO()
        with (patch.object(st, "DEFAULT_DB", default),
              patch.object(vector, "ENABLED", True),
              patch.object(pull, "layers") as layers,
              patch.object(vector, "_post", return_value={}) as post):
            for db in (self.dir / "scratch.db", ":memory:"):
                with closing(sqlite3.connect(db)) as conn:
                    tidy_once(conn, log=log, tasks=[task], state=state, now=1000)
                state.unlink()
            layers.assert_not_called()
            post.assert_not_called()

            layers.return_value.stmts = {}
            layers.return_value.nodes = {}
            with closing(sqlite3.connect(default)) as conn:
                tidy_once(conn, log=log, tasks=[task], state=state, now=1000)
                layers.assert_called_once_with(conn)
            post.assert_called_once_with("/active", {"ids": []}, 60)
            self.assertNotIn("出错", log.getvalue())

    def test_pick(self):
        """预览按额度选模型（2026-10-20）：周额度用得少的先；5 小时快用完、用不了的往后；读不到的最后。"""
        def q(codex, claude):
            return lambda names: [x for x in (codex, claude) if x["name"] in names]
        def w(name, h5, week, ok=True):
            return {"name": name, "ok": ok, "windows": [{"name": "5h", "used": h5}, {"name": "week", "used": week}]}
        names = ["sol62", "sonnet"]
        self.assertEqual(pick(names, q(w("codex", 0, 10), w("claude", 0, 58))), ["sol62", "sonnet"])
        self.assertEqual(pick(names, q(w("codex", 0, 70), w("claude", 0, 58))), ["sonnet", "sol62"])
        self.assertEqual(pick(names, q(w("codex", 0, 70), w("claude", 85, 20))), ["sol62", "sonnet"])
        self.assertEqual(pick(names, q(w("codex", 0, 70), w("claude", 0, 20, ok=False))), ["sol62", "sonnet"])
        self.assertEqual(pick(names, q({"name": "codex", "error": "x"}, w("claude", 0, 90))), ["sonnet", "sol62"])

    def test_lock(self):
        a = lock("x", self.dir)
        self.assertIsNotNone(a)
        self.assertIsNone(lock("x", self.dir))          # 第二个实例拿不到
        a.close()
        self.assertIsNotNone(lock("x", self.dir))

    def test_rest(self):
        """叫醒（observe 设计“叫醒”）：休眠中叫醒文件被碰就提前醒；一轮跑着时被碰过的，跑完立即醒；没人碰就睡满。"""
        import threading
        saved = rhythm.WAKE_POLL, rhythm.WAKE_SETTLE
        rhythm.WAKE_POLL, rhythm.WAKE_SETTLE = 0.01, 0
        try:
            wake = self.dir / "observe.wake"
            since = _touched(wake)                                     # 还没有文件
            t = time.monotonic()
            self.assertFalse(_rest(wake, since, 0.05))
            self.assertGreaterEqual(time.monotonic() - t, 0.05)
            threading.Timer(0.05, wake.touch).start()
            t = time.monotonic()
            self.assertTrue(_rest(wake, since, 30))
            self.assertLess(time.monotonic() - t, 5)
            since = _touched(wake)
            os.utime(wake, ns=(since + 10**9, since + 10**9))            # 跑这一轮时被碰过
            self.assertTrue(_rest(wake, since, 30))
            since = _touched(wake)                                       # 库里的输入变了也醒（G2：form 看新的 E、申请）
            inputs = {"n": 1}
            threading.Timer(0.05, lambda: inputs.update(n=2)).start()
            t = time.monotonic()
            self.assertTrue(_rest(wake, since, 30, watch=lambda: inputs["n"], seen=1))
            self.assertLess(time.monotonic() - t, 5)
            self.assertFalse(_rest(wake, since, 0.05, watch=lambda: 2, seen=2))
        finally:
            rhythm.WAKE_POLL, rhythm.WAKE_SETTLE = saved

    def test_watch(self):
        """休眠时各循环看库里自己的输入：form 看最新的 E 和写给 form 的申请，observe 看写给 observe 的申请。"""
        conn = st.connect(self.dir / "engram.db")
        before = _form_inputs(conn), _requests_to("observe")(conn)
        me = st.main_operator(conn, "m")
        st.request(conn, st.MAIN, "form", {"session": [1]}, "这段会话切错了", me)
        conn.commit()
        self.assertNotEqual(_form_inputs(conn), before[0])
        self.assertEqual(_requests_to("observe")(conn), before[1])
        st.request(conn, st.MAIN, "observe", {"turn": [1]}, "读掉尾巴", me)
        conn.commit()
        self.assertNotEqual(_requests_to("observe")(conn), before[1])

    def test_observe_once(self):
        f = self.dir / "s.jsonl"
        f.write_text("x")
        sess = Session("dsh", "s1", str(f), started="2026-01-01T00:00:00Z", cwd="/w")
        src = Source(f, sess, [Turn("一", "答", closed=True), Turn("二", "答", closed=True)])
        models = {"preview": Model(["### 第 1–2 轮\n读法：粗读\n"]), "deep": Model([]),
                  "rough": Model([f"### 事件1\n{U}说一。\n来源：1:U1"])}
        db = self.dir / "engram.db"
        new, done, env = observe_loop(db, once=True, log=io.StringIO(), models=models, modules={"dsh": src})
        self.assertEqual((new, done, env), (2, 2, 0))                         # 采了两轮，预览一次、粗读一次
        conn = st.connect(db)
        causes = {r[0] for r in conn.execute("SELECT o.cause FROM occurrence o JOIN act_detail a ON a.occurrence=o.id")}
        self.assertEqual(causes, {"schedule"})
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM event").fetchone()[0], 1)
        held = lock("observe", self.dir)                                    # 跑完一轮放开了锁
        self.assertIsNotNone(held)
        held.close()

    def test_wake_during_observe_retry_collects_without_calling_models(self):
        class Limited(Model):
            def __call__(self, prompt):
                raise RuntimeError("You've hit your usage limit")

        path = self.dir / "s.jsonl"
        path.write_text("一")
        session = Session("dsh", "s1", str(path), started="2026-01-01T00:00:00Z", cwd="/w")
        source = Source(path, session, [Turn("一", "答", closed=True)])
        db = self.dir / "engram.db"
        models = {"preview": Model(["### 第 1 轮\n读法：粗读", "### 第 2 轮\n读法：粗读"]),
                  "rough": Limited([]), "deep": Model([])}

        def wake():
            return observe_loop(db, once=True, log=io.StringIO(), models=models, modules={"dsh": source})

        self.assertEqual(wake(), (1, 2, 1))
        path.write_text("一二")
        source.turns.append(Turn("二", "答", closed=True))
        self.assertEqual(wake(), (1, 0, 0))
        models["rough"] = Model(["无", "无"])
        with patch.object(time, "time", return_value=time.time() + rhythm.INTERVAL + 1):
            self.assertEqual(wake(), (0, 3, 0))
        self.assertEqual(wake(), (0, 0, 0))

    def test_form_waits_across_wakes_then_probes(self):
        conn = st.connect(self.dir / "engram.db")
        self.addCleanup(conn.close)
        with patch.object(rhythm.form, "run", side_effect=[(2, 2), (1, 0), (0, 0)]) as run:
            self.assertEqual(rhythm.form_once(conn, log=io.StringIO()), (2, 2))
            self.assertEqual(rhythm.form_once(conn, log=io.StringIO()), (0, 0))
            self.assertEqual(run.call_count, 1)
            with patch.object(time, "time", return_value=time.time() + rhythm.INTERVAL + 1):
                self.assertEqual(rhythm.form_once(conn, log=io.StringIO()), (1, 0))
                self.assertTrue(run.call_args.kwargs["retrying"])
            self.assertEqual(rhythm.form_once(conn, log=io.StringIO()), (0, 0))
            self.assertFalse(run.call_args.kwargs["retrying"])

    def test_form_once(self):
        f = self.dir / "s.jsonl"
        f.write_text("x")
        sess = Session("dsh", "s1", str(f), started="2026-01-01T00:00:00Z", cwd="/w")
        src = Source(f, sess, [Turn("一", "答", closed=True), Turn("二", "答", closed=True)])
        db = self.dir / "engram.db"
        observe_loop(db, once=True, log=io.StringIO(), modules={"dsh": src},
                     models={"preview": Model(["### 第 1–2 轮\n读法：粗读\n"]), "deep": Model([]),
                             "rough": Model([f"### 事件1\n{U}说一。\n来源：1:U1"])})
        conn = st.connect(db)
        eid = conn.execute("SELECT id FROM event").fetchone()[0]
        models = {"pack": Model([f"名字：一\n主题：说一\n### 陈述1\n{U}说一。\n来源：E{eid}\n"]),
                  "induce": Model(["无"]),
                  "label": Model(["名字：一\n停在：说了一（陈述1）\n索引词：\n- 一号\n"]),
                  "attach": Model([]), "attach_lines": Model(["挂到：新线 一号｜为什么：新的目标"])}
        self.assertEqual(form_loop(db, once=True, log=io.StringIO(), models=models), (4, 0))   # 整理、归纳、起名、挂线
        causes = {r[0] for r in conn.execute("SELECT o.cause FROM occurrence o JOIN act_detail a ON a.occurrence=o.id "
                                             "WHERE a.process='form'")}
        self.assertEqual(causes, {"schedule"})
        self.assertEqual(conn.execute("SELECT name FROM topic_line").fetchone()[0], "一号")
        held = lock("form", self.dir)                                       # 跑完一轮放开了锁
        self.assertIsNotNone(held)
        held.close()


    def test_reobserve(self):
        """再观察和新会话走同一个队列（2026-10-19）：只被旧版本逐轮观察过的轮次，用当前做法预览、读。"""
        f = self.dir / "s.jsonl"
        f.write_text("x")
        sess = Session("dsh", "s1", str(f), started="2026-01-01T00:00:00Z", cwd="/w")
        src = Source(f, sess, [Turn("一", "答", closed=True), Turn("二", "答", closed=True)])
        db = self.dir / "engram.db"
        conn = st.connect(db)
        from ..engram.observe import collect
        collect.run(conn, sources=("dsh",), log=io.StringIO(), modules={"dsh": src})
        old = st.operator(conn, "old", "observe", "observer")
        for (t,) in conn.execute("SELECT occurrence FROM turn_detail").fetchall():
            a = st.occurrence(conn, "act", old, outcome="ok", scale="turn")
            st.write_act(conn, a, "observe", "split", st.dumps({"turn": t}), "", "", "{}")
        conn.commit()
        models = {"preview": Model(["### 第 1–2 轮\n读法：粗读\n"]), "deep": Model([]),
                  "rough": Model([f"### 事件1\n{U}说一。\n来源：1:U1"])}
        observe.request_reobserve(conn, [("dsh", "s1")], "再观察", st.main_operator(conn, "m"))
        conn.commit()
        self.assertEqual(observe_loop(db, once=True, log=io.StringIO(), models=models, modules={}), (0, 2, 0))   # 预览、粗读
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM event").fetchone()[0], 1)
        # 点名申请在下一批观察里纠正（2026-10-21）：排在新原话后面
        e, = [r[0] for r in conn.execute("SELECT id FROM event WHERE relations='[]' AND born IN "
                                         "(SELECT occurrence FROM act_detail WHERE step='rough')")]
        st.request(conn, st.MAIN, "observe", {"event": [e]}, "说话人不对", st.main_operator(conn, "m"), cause="manual")
        conn.commit()
        models["rough"] = Model([f"### 核对\nE{e}：改正。\n\n### 事件1\n我说一。\n来源：1:A1\n取代：E{e}"])
        self.assertEqual(observe_loop(db, once=True, log=io.StringIO(), models=models, modules={}), (0, 1, 0))
        self.assertEqual(observe.superseded(conn) & {e}, {e})

    def test_idle_releases_write(self):
        """没活干的一轮也不留写事务：登记 Operator 之后不提交，另一个循环就写不进库（的真实案例，2026-10-19）。"""
        from . import form_once, observe_once
        conn = st.connect(self.dir / "engram.db")
        models = {"preview": Model([]), "deep": Model([]), "rough": Model([])}
        self.assertEqual(observe_once(conn, log=io.StringIO(), models=models, modules={}), (0, 0, 0))
        self.assertFalse(conn.in_transaction)
        models = {"pack": Model([]), "label": Model([]), "attach": Model([]), "attach_lines": Model([])}
        self.assertEqual(form_once(conn, log=io.StringIO(), models=models), (0, 0))
        self.assertFalse(conn.in_transaction)

class RegisterTest(unittest.TestCase):
    """常驻服务的注册（2026-10-29）：unit 和 plist 由同一份定义生成；两个平台的日志都读成 (时刻, 正文)，
    launchd 下日志每行由 stamp 补时刻，按时刻取近几个小时的。"""

    def test_render(self):
        from . import register as r
        u = r.unit("memory-harness-form", python="/py", path="/a:/b")
        self.assertIn("ExecStart=/py -m mh rhythm --form", u)
        self.assertIn("Environment=PATH=/a:/b", u)
        self.assertIn("Restart=on-failure", u)
        import plistlib
        d = plistlib.loads(r.plist("memory-harness-tidy", python="/py", path="/a").encode())
        self.assertEqual(d["Label"], "memory-harness-tidy")
        self.assertEqual(d["ProgramArguments"], ["/py", "-m", "mh", "rhythm", "--tidy"])
        self.assertEqual(d["EnvironmentVariables"][r.STAMP_ENV], "1")
        self.assertEqual(d["KeepAlive"], {"SuccessfulExit": False})
        self.assertEqual(d["StandardOutPath"], d["StandardErrorPath"])

    def test_proxy_env(self):
        """注册时 shell 里的代理带进 launchd 服务（2026-11-26：launchd 不读 ~/.zshenv）；没设的不带。"""
        from unittest import mock
        from . import register as r
        env = {"HTTPS_PROXY": "http://p:1", "NO_PROXY": "localhost", "HTTP_PROXY": "", "HOME": "/h"}
        self.assertEqual(r.proxy_env(env), {"HTTPS_PROXY": "http://p:1", "NO_PROXY": "localhost"})
        import plistlib
        with mock.patch.dict(r.os.environ, {"HTTPS_PROXY": "http://p:1"}, clear=False):
            d = plistlib.loads(r.plist("memory-harness-form", python="/py", path="/a").encode())
        self.assertEqual(d["EnvironmentVariables"]["HTTPS_PROXY"], "http://p:1")

    def test_mh_env(self):
        """注册时设了的 MH_HOME、MH_INSTANCE、MH_DB 换成绝对路径写进服务（2026-12-03）；没设的不写。"""
        from unittest import mock
        from . import register as r
        self.assertEqual(r.mh_env({"MH_HOME": "/d/mh", "MH_DB": "", "HOME": "/h"}), {"MH_HOME": "/d/mh"})
        env = {"MH_HOME": "/d/my mh", "MH_INSTANCE": "/c/i.toml"}
        import plistlib
        with mock.patch.dict(r.os.environ, env, clear=False):
            r.os.environ.pop("MH_DB", None)
            u = r.unit("memory-harness-form", python="/py", path="/a")
            d = plistlib.loads(r.plist("memory-harness-form", python="/py", path="/a").encode())
        self.assertIn('Environment="MH_HOME=/d/my mh"', u)
        self.assertIn('Environment="MH_INSTANCE=/c/i.toml"', u)
        self.assertNotIn("MH_DB", u)
        self.assertEqual({k: d["EnvironmentVariables"].get(k) for k in r.MH_VARS}, {**env, "MH_DB": None})

    def test_journal_lines(self):
        from unittest import mock
        from . import register as r
        out = ("-- No entries --\n2026-10-20T09:00:00+09:00 host python3[1]: [预览] x：env_error：坏了\n"
               "2026-10-20T09:05:00+09:00 host python3[1]: 本轮出错：E('a: b')")
        with mock.patch.object(r, "PLATFORM", "systemd"), mock.patch.object(r, "_run", return_value=out):
            got = r.lines("memory-harness-observe", 6)
        self.assertEqual(got, [("2026-10-20T09:00:00+09:00", "[预览] x：env_error：坏了"),
                               ("2026-10-20T09:05:00+09:00", "本轮出错：E('a: b')")])

    def test_stamped_file(self):
        from datetime import datetime
        from . import register as r
        buf = io.StringIO()
        w = r._Stamped(buf)
        w.write("本轮出错：x\nTrace")
        w.write("back\n")
        text = buf.getvalue().splitlines()
        self.assertEqual(len(text), 2)
        self.assertTrue(text[1].endswith(" Traceback"))             # 半行接着写，不重复补时刻
        log = Path(tempfile.mkdtemp()) / "x.log"
        log.write_text("2026-10-20T01:00:00+09:00 旧的\n没有时刻的行\n2026-10-20T08:00:00+09:00 本轮出错：y\n")
        now = datetime.fromisoformat("2026-10-20T09:00:00+09:00")
        self.assertEqual(r._file_lines(log, 6, now=now), [("2026-10-20T08:00:00+09:00", "本轮出错：y")])
        self.assertEqual(r._file_lines(log.with_name("没有.log"), 6, now=now), [])


class RoundTest(unittest.TestCase):
    """一轮放进子进程（2026-11-26）：常驻的只剩锁、叫醒、休眠。"""

    def test_due(self):
        from . import _due
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / "tidy-state.json"
            tasks = [("a", "程序", 60, None), ("b", "程序", 3600, None)]
            self.assertTrue(_due(tasks, state, now=1000))                           # 没跑过的：到期
            state.write_text(json.dumps({"a": 990, "b": 990}))
            self.assertFalse(_due(tasks, state, now=1000))
            self.assertTrue(_due(tasks, state, now=1050))                           # a 到了

    def test_child(self):
        from unittest import mock
        from . import BUSY_EXIT, _child
        log = io.StringIO()
        for code, busy in ((0, False), (BUSY_EXIT, True), (1, False)):
            with mock.patch("subprocess.run", return_value=mock.Mock(returncode=code)) as run:
                self.assertEqual(_child(["--form"], None, log), busy)
            argv = run.call_args[0][0]
            self.assertEqual(argv[1:], ["-m", "mh", "rhythm", "--form", "--round"])
        self.assertIn("退出码 1", log.getvalue())

    def test_order_cached_in_file(self):
        from unittest import mock
        from . import _order, _picked
        from ..engram import observe
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(_picked, {"at": 0.0, "order": None}), \
                mock.patch.dict(observe.POOL, {"preview": ("sol62", "sonnet")}):     # 池由实例配置 [observe].preview_pool 定，缺省只有 sol62
            path = Path(d) / "preview-order.json"
            with mock.patch(f"{__package__}.pick", return_value=["sonnet", "sol62"]) as p:
                self.assertEqual(_order(path), ["sonnet", "sol62"])
            _picked.update(at=0.0, order=None)                                       # 下一轮是新进程：从文件读，不再查额度
            with mock.patch(f"{__package__}.pick") as p:
                self.assertEqual(_order(path), ["sonnet", "sol62"])
                p.assert_not_called()
            import json, time
            path.write_text(json.dumps({"at": time.time(), "order": ["sonnet", "sol"]}))   # 池里换了定义名：旧名单作废
            _picked.update(at=0.0, order=None)
            with mock.patch(f"{__package__}.pick", return_value=["sol62", "sonnet"]) as p:
                self.assertEqual(_order(path), ["sol62", "sonnet"])
                p.assert_called_once()


if __name__ == "__main__":
    unittest.main()
