"""占用的测试：先到先得、冲突才挡、看守按表认树补票、刚出现就挡的暂停、轮到了继续、卸模型、未注册只记、检查点让出。

python3 -m unittest mh.rhythm.hold_test
"""
import io
import json
import os
import signal
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from . import hold

TABLE = {"tasks": {"build": {"match": r"(^|/)(cargo|xcodebuild)( |$)"}, "llm": {"unload": True, "detect": "router", "idle_minutes": 5}},
         "conflicts": [{"tasks": ["build", "llm"]}, {"tasks": ["build", "build"]}],
         "unregistered_mb": 2048, "ignore": "llama-server"}
ME = 501


def procs(*rows):
    """(pid, ppid, rss_mb, cmd[, 累计 CPU 秒])，都在受调度账户里。"""
    return {r[0]: hold.Process(r[1], ME, r[2] << 10, r[3], r[4] if len(r) > 4 else 0, "first", "S") for r in rows}


class WatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "holds"
        self.now, self.sent, self.unloaded, self.log = {}, [], [], io.StringIO()
        self.stopped = set()                             # 模拟内核状态，看守重启时仍在
        self.models, self.t = [], 1000.0
        self.w = self.watch()

    def watch(self):
        return hold.Watch(root=self.root, table=TABLE, log=self.log, ps=self.ps, kill=self.kill,
                          run_unload=lambda: self.unloaded.append(1) or ["q36"], uids={ME},
                          unregistered=Path(self.tmp.name) / "unreg.jsonl",
                          loaded=lambda: self.models, clock=lambda: self.t)

    def ps(self):
        return {pid: p._replace(state="T") if (pid, p.born) in self.stopped else p for pid, p in self.now.items()}

    def kill(self, pid, sig):
        self.sent.append((pid, sig))
        identity = (pid, self.now[pid].born)
        if sig == signal.SIGSTOP:
            self.stopped.add(identity)
        elif sig == signal.SIGCONT:
            self.stopped.discard(identity)

    def tearDown(self):
        self.tmp.cleanup()

    def test_tree_root_and_children(self):
        p = procs((10, 1, 0, "bash check.sh core"), (11, 10, 1, "cargo test"), (12, 11, 3, "rustc foo"),
                  (13, 11, 0, "cargo metadata"))
        self.assertEqual(hold.roots(p, {ME}, TABLE), {11: "build"})          # 下面的 cargo 不另算一棵
        self.assertEqual(sorted(hold.subtree(p, 11)), [11, 12, 13])

    def test_first_build_runs_and_unloads(self):
        self.now = procs((11, 1, 1, "cargo build"))
        self.w.tick()
        [t] = hold.tickets(self.root, lambda pid: True)
        self.assertIn("started", t)
        self.assertEqual(self.unloaded, [1])
        self.assertEqual(self.sent, [])

    def test_second_build_paused_then_continued(self):
        self.now = procs((11, 1, 1, "cargo build"))
        self.w.tick()
        self.now = procs((11, 1, 1, "cargo build"), (21, 1, 1, "cargo test"), (22, 21, 1, "rustc x"))
        self.w.tick()
        self.assertEqual(sorted(self.sent), [(21, signal.SIGSTOP), (22, signal.SIGSTOP)])
        self.assertIn("暂停 build", self.log.getvalue())
        self.sent.clear()
        self.now = procs((21, 1, 1, "cargo test"), (22, 21, 1, "rustc x"))       # 第一棵跑完了
        self.w.tick()
        self.assertEqual(sorted(self.sent), [(21, signal.SIGCONT), (22, signal.SIGCONT)])
        self.assertIn("继续 build", self.log.getvalue())

    def test_running_tree_never_paused_by_later(self):
        """先到的 llm（Python 里的 held）占着时，后来的编译停住；编译先跑起来的，后来的 llm 只能等，看守不动编译。"""
        self.now = procs((11, 1, 1, "cargo build"))
        self.w.tick()
        self.root.mkdir(exist_ok=True)
        (self.root / "9.json").write_text(json.dumps({"task": "llm", "pid": os.getpid(), "seq": time.time_ns()}))
        self.now.update(procs((os.getpid(), 1, 0, "python")))
        self.w.tick()
        self.assertEqual(self.sent, [])

    def test_direct_session_goes_first(self):
        """直接调本地模型：拿高优先级的票，后来的编译停住；先在跑的编译不动；空闲满 5 分钟撤票，编译继续并卸模型。"""
        self.now = procs((11, 1, 1, "cargo build"))
        self.w.tick()                                                         # 编译先跑起来
        self.unloaded.clear()
        self.models = ["q36"]
        server = (40, 1, 20000, "llama-server --alias q36 --port 5", 10.0)
        self.now = procs((11, 1, 1, "cargo build"), server)
        self.w.tick()
        self.assertIn("直接用本地模型 q36", self.log.getvalue())
        self.assertEqual(self.sent, [])                                       # 跑着的编译不抢
        self.now = procs(server[:4] + (11.0,), (21, 1, 1, "cargo test"))     # 编译换了一棵，会话还在用
        self.t += 3
        self.w.tick()
        self.assertEqual(self.sent, [(21, signal.SIGSTOP)])
        self.sent.clear()
        self.t += 301                                                         # 之后一直没动
        self.now = procs(server[:4] + (11.0,), (21, 1, 1, "cargo test"))
        self.w.tick()
        self.assertIn("空闲 5 分钟", self.log.getvalue())
        self.assertEqual(self.sent, [(21, signal.SIGCONT)])
        self.assertEqual(self.unloaded, [1])

    def test_direct_jumps_queue(self):
        """排着的普通票后面来了直接会话：会话排到前面。"""
        a = {"task": "build", "pid": 1, "seq": 1, "file": "1.json"}
        b = {"task": "llm", "pid": 2, "seq": 2, "file": "2.json", "priority": "high", "started": 0}
        self.assertEqual(hold.blockers("build", a, table=TABLE, ts=[a, b]), [b])

    def test_unregistered_noted_once(self):
        self.now = procs((30, 1, 3000 >> 0, "node big"), (31, 1, 9000, "llama-server -m x"), (32, 1, 10, "small"))
        self.w.tick()
        self.w.tick()
        rows = [json.loads(x) for x in (Path(self.tmp.name) / "unreg.jsonl").read_text().splitlines()]
        self.assertEqual([r["pid"] for r in rows], [30])

    def test_other_users_untouched(self):
        self.now = procs((11, 1, 1, "cargo build"))
        self.now[11] = self.now[11]._replace(uid=502)                        # 只读账户里的编译不补票
        self.w.tick()
        self.assertEqual(hold.tickets(self.root, lambda pid: True), [])

    def test_detached_ibtoold_and_restart(self):
        self.now = procs((11, 1, 1, "cargo test"), (21, 1, 1, "xcodebuild archive"),
                         (22, 21, 1, "actool"), (23, 22, 1, "ibtoold"))
        self.w.tick()
        self.assertEqual(self.stopped, {(21, "first"), (22, "first"), (23, "first")})
        self.sent.clear()
        self.now[23] = self.now[23]._replace(ppid=1)
        self.w = self.watch()
        self.w.tick()                                  # 还在等前面的 cargo，脱树的辅助进程已经能继续
        self.assertEqual(self.sent, [(23, signal.SIGCONT)])
        del self.now[11]
        self.sent.clear()
        self.w.tick()
        self.assertEqual(sorted(self.sent), [(21, signal.SIGCONT), (22, signal.SIGCONT)])
        self.assertFalse(self.stopped)
        self.assertFalse(self.w.stopped_file.exists())

    def test_dead_root_and_reused_pids(self):
        self.now = procs((11, 1, 1, "cargo test"), (21, 1, 1, "xcodebuild archive"),
                         (22, 21, 1, "ibtoold"), (23, 21, 1, "actool"))
        self.w.tick()
        self.now[22] = self.now[22]._replace(ppid=1)
        self.now[23] = self.now[23]._replace(ppid=1, born="another")
        del self.now[21]
        hold.tickets(self.root, self.now.__contains__)  # quota 先读过，把根进程的旧票删了
        self.now[21] = self.now[23]                     # 旧根的 PID 也被重用
        self.sent.clear()
        self.watch().tick()
        self.assertEqual(self.sent, [(22, signal.SIGCONT)])

    def test_only_own_stops_and_new_children(self):
        self.now = procs((11, 1, 1, "cargo test"), (21, 1, 1, "xcodebuild archive"),
                         (22, 21, 1, "already suspended"), (23, 21, 1, "other account"))
        self.stopped.add((22, "first"))
        self.now[23] = self.now[23]._replace(uid=502)
        self.w.tick()
        self.now.update(procs((24, 21, 1, "new helper")))
        self.w.tick()
        del self.now[11]
        self.w.tick()
        self.assertEqual(self.sent, [(21, signal.SIGSTOP), (24, signal.SIGSTOP),
                                     (21, signal.SIGCONT), (24, signal.SIGCONT)])
        self.assertEqual(self.stopped, {(22, "first")})

    def test_restart_after_grant_before_continue(self):
        self.now = procs((11, 1, 1, "cargo test"), (21, 1, 1, "xcodebuild archive"))
        self.w.tick()
        del self.now[11]
        with patch.object(self.w, "kill", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.w.tick()                                 # 票已经放行，CONT 还没发
        self.sent.clear()
        self.watch().tick()
        self.assertEqual(self.sent, [(21, signal.SIGCONT)])

    def test_restart_mid_stop(self):
        self.now = procs((11, 1, 1, "cargo test"), (21, 1, 1, "xcodebuild archive"), (22, 21, 1, "ibtoold"))

        def interrupt(pid, sig):
            if pid == 22:
                raise InterruptedError
            self.kill(pid, sig)

        with patch.object(self.w, "kill", side_effect=interrupt), self.assertRaises(InterruptedError):
            self.w.tick()
        self.assertEqual(self.stopped, {(21, "first")})
        self.w = self.watch()
        self.w.tick()
        self.assertEqual(self.stopped, {(21, "first"), (22, "first")})
        del self.now[11]
        self.w.tick()
        self.assertFalse(self.stopped)

    def test_reused_root_queues_again(self):
        self.now = procs((11, 1, 1, "cargo test"), (21, 1, 1, "xcodebuild archive"))
        self.w.tick()
        self.now[11] = self.now[11]._replace(born="another")
        self.sent.clear()
        self.w.tick()
        self.assertEqual(self.sent, [(11, signal.SIGSTOP), (21, signal.SIGCONT)])

    def test_legacy_stopped_tree(self):
        self.now = procs((21, 1, 1, "xcodebuild archive"), (22, 21, 1, "ibtoold"))
        self.root.mkdir()
        (self.root / "old.json").write_text(json.dumps({"task": "build", "pid": 21, "seq": 1,
                                                        "tree": True, "why": "xcodebuild archive"}))
        self.stopped.update([(21, "first"), (22, "first")])
        self.w.tick()
        self.assertEqual(self.sent, [(21, signal.SIGCONT), (22, signal.SIGCONT)])


class HeldTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.kw = {"root": self.root, "table": TABLE, "poll": 0.05, "run_unload": lambda: []}

    def tearDown(self):
        self.tmp.cleanup()

    def test_fcfs_waiting_also_blocks(self):
        a = {"task": "llm", "pid": os.getpid(), "seq": 1, "file": "1.json"}
        b = {"task": "build", "pid": os.getpid(), "seq": 2, "file": "2.json"}
        self.assertEqual(hold.blockers("llm", a, table=TABLE, ts=[a, b]), [])
        self.assertEqual(hold.blockers("build", b, table=TABLE, ts=[a, b]), [a])

    def test_checkpoint_without_waiter_keeps_going(self):
        with hold.held("llm", log=io.StringIO(), **self.kw):
            self.assertFalse(hold.checkpoint())
        self.assertFalse(hold.checkpoint())

    def test_checkpoint_yields_to_waiter(self):
        """llm 占着，build 来排队；llm 到了检查点让出，build 做完，llm 再接着跑。"""
        order, log = [], io.StringIO()
        with hold.held("llm", log=log, **self.kw):
            order.append("llm 第一项")

            def build():
                with hold.held("build", log=log, **self.kw):
                    order.append("build")
            th = threading.Thread(target=build)
            th.start()
            me = next(t for t in hold.tickets(self.root) if t["task"] == "llm")
            while not hold.waiting(me, self.root, TABLE):
                time.sleep(0.02)
            order.append("llm 等着时还在跑")
            self.assertTrue(hold.checkpoint())
            th.join()
            order.append("llm 第二项")
        self.assertEqual(order, ["llm 第一项", "llm 等着时还在跑", "build", "llm 第二项"])

    def test_unknown_task_runs_directly(self):
        log = io.StringIO()
        with hold.held("nope", log=log, **self.kw) as t:
            self.assertIsNone(t)
        self.assertIn("负载表里没有", log.getvalue())


if __name__ == "__main__":
    unittest.main()
