"""原语与存储的测试：不可变、三种标记、错误分类、原文段落编号、申请。只测这一层。

python3 -m unittest mh.engram.store.test
"""
import os
import sqlite3
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from . import NA, NOT_DONE, UNKNOWN, absent, connect, iso, occurrence, operator
from .. import store as st


class ResourceTest(unittest.TestCase):
    def test_explicit_development_and_external_defaults(self):
        from . import instance
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            development = root / "development.md"
            with mock.patch.object(instance, "_D", {}), mock.patch.object(instance, "PATH", root / "instance.toml"):
                self.assertEqual(instance.resource("standing", development, "standing.md"), root / "standing.md")
                development.write_text("local")
                self.assertEqual(instance.resource("standing", development, "standing.md"), development)
            with mock.patch.object(instance, "_D", {"resources": {"standing": str(root / "explicit.md")}}):
                self.assertEqual(instance.resource("standing", development, "standing.md"), root / "explicit.md")


class ConnectTest(unittest.TestCase):
    def test_cleanup_requires_toml_boolean_true(self):
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as d:
            config = Path(d) / "instance.toml"
            for value, enabled in [('true', 'True'), ('false', 'False'), ('"false"', 'False'), ('1', 'False')]:
                config.write_text(f"[observe]\nclean_empty_sessions={value}\n")
                out = subprocess.check_output([sys.executable, "-c", "from mh.engram.store.instance import CLEAN_EMPTY; print(CLEAN_EMPTY)"],
                                              env={**os.environ, "MH_INSTANCE": str(config)}, text=True)
                self.assertEqual(out.strip(), enabled)

    def test_connect_patterns_must_be_string_list(self):
        """[connect] 的路径写成别的类型（布尔、数字）：告警、按没配，不让每个入口都退出 1（astra 五审）。"""
        import contextlib
        import io as _io
        from . import instance as i
        err = _io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(i._patterns(True), ())
            self.assertEqual(i._patterns([1]), ())
        self.assertIn("字符串列表", err.getvalue())
        self.assertEqual(i._patterns("/bench"), ("/bench",))

    def test_under_wildcards(self):
        """[connect] 的两项是路径的通配符（用户 2026-11-14：`*tmp`）：路径本身或任一上级对上就算，~ 先展开。"""
        from . import instance as i
        with mock.patch.dict(os.environ, {"HOME": "/home/user"}):     # 家目录不能在 /tmp 下，不然 *tmp 会盖住反例
            home = "/home/user"
            pats = i._patterns(["*tmp", "~/bench"])
            self.assertEqual(pats, ("*tmp", home + "/bench"))
            for cwd, want in ((home + "/projects/dsh/tmp", True), (home + "/tmp/a/b", True), ("/tmp/x", True),
                              (home + "/bench/sub", True), (home + "/benchmark", False), (home + "/attempt", False), ("", False)):
                self.assertEqual(i.under(cwd, pats), want, cwd)
            self.assertFalse(i.under(st.unworktree(home + "/memory-harness/tmp/worktrees/x"), pats))   # 先算回仓库：mh 的 worktree 不算 tmp

    def test_client_homes(self):
        """客户端推来的 cwd（2026-11-26：客户端的 /home/<名>/…）先换成服务机家目录下的，再认工作区、对 [connect]。"""
        from . import instance as i
        with mock.patch.dict(os.environ, {"HOME": "/Users/me"}), mock.patch.object(i, "CLIENT_HOMES", ("/home/u",)):
            self.assertEqual(i.local("/home/u/bench/runs/a"), "/Users/me/bench/runs/a")
            self.assertEqual(i.local("/home/u"), "/Users/me")
            self.assertEqual(i.local("/home/u.old/x"), "/home/u.old/x")       # 前缀要到一整节
            self.assertEqual(i.local("/tmp/x"), "/tmp/x")
            self.assertEqual(i.local(None), "")
            self.assertTrue(i.under("/home/u/bench/runs/a", i._patterns(["~/bench"])))
            with mock.patch.object(st, "WORKSPACE_DIRS", {"/Users/me/proj/dsh/nas": "nas"}):
                self.assertEqual(st.workspace("/home/u/proj/dsh/nas/sub"), "nas")
            with mock.patch.object(st, "MANAGING", {"home": "/Users/me"}):
                self.assertEqual(st.workspace("/home/u"), "home")              # 家目录按管理工作区的名字，不取本机家目录的名字


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.db = self.dir / "engram.db"
        self.conn = connect(self.db)

    def test_markers_and_time(self):
        self.assertTrue(absent(UNKNOWN) and absent(NOT_DONE) and absent(NA))
        self.assertFalse(absent("未知") or absent(0) or absent(""))
        self.assertEqual(iso("2026-10-02 00:00:05"), "2026-10-02T00:00:05Z")
        self.assertEqual(iso("2026-10-02 00:00:05", 5), "2026-10-02T00:00:00Z")
        self.assertEqual(iso(""), UNKNOWN)

    def test_usage_rows(self):
        from . import cost, usage_rows
        codex = {"input_tokens": 19150, "cached_input_tokens": 12032, "cache_write_input_tokens": 0, "output_tokens": 2345}
        self.assertEqual(cost(54, usage_rows(codex))["tokens"], {"input": 7118, "output": 2345, "cache_read": 12032})
        claude = {"input_tokens": 2, "cache_creation_input_tokens": 310, "cache_read_input_tokens": 20035, "output_tokens": 6044}
        self.assertEqual(cost(30, usage_rows(claude))["tokens"], {"input": 2, "output": 6044, "cache_read": 20035, "cache_write": 310})
        self.assertEqual(usage_rows([{"inputTokens": 5}]), [{"inputTokens": 5}])
        self.assertEqual(cost(1, usage_rows(None))["tokens"], UNKNOWN)

    def test_self_root(self):
        """self 的整个目录都是 self，醒来的子目录也是；不靠实例配置（2026-11-08）。"""
        self.assertEqual(st.workspace(str(st.SELF_ROOT / "2026-11-08-自语标记")), "self")
        self.assertEqual(st.workspace(str(st.SELF_ROOT)), "self")

    def test_workspace(self):
        """工作区：按目录的映射（最长前缀）优先，其余取 cwd 最后一节；旧名字读的时候换成映射后的（2026-10-21）。"""
        h = "/h"
        dirs = {f"{h}/p/dsh/nas": "nas", f"{h}/p/dsh/mobile-ui": "dsh", f"{h}/p/dsh/tmp": "tmp", f"{h}/.dsh": "dsh",
                f"{h}/.dsh/.memory": ".memory", f"{h}/p/memory-system": ".memory"}      # 测试自己的映射，不读这台机器的实例配置
        with mock.patch.dict(st.WORKSPACE_DIRS, dirs, clear=True):
            self.assertEqual([st.workspace(f"{h}/{p}") for p in ("p/dsh/nas", "p/dsh/mobile-ui/x", "p/dsh", ".dsh",
                                                                  ".dsh/.memory", "p/memory-system", "p/nas")],
                             ["nas", "dsh", "dsh", "dsh", ".memory", ".memory", "nas"])
            self.assertEqual((st.workspace(h), st.workspace(f"{h}/r/.claude/worktrees/w"), st.workspace("")), ("h", "r", ""))
        with tempfile.TemporaryDirectory() as d:                     # Zeron 的 worktree：按 .git 的 gitdir 算回主仓库；删了按项目名（2026-11-07）
            wt = Path(d, ".zeron/worktrees/proj/aspen")
            wt.mkdir(parents=True)
            (wt / ".git").write_text(f"gitdir: {d}/src/real-repo/.git/worktrees/aspen\n")
            self.assertEqual(st.unworktree(f"{wt}/mh/a.py"), f"{d}/src/real-repo/mh/a.py")
            with mock.patch.dict(st.WORKSPACE_DIRS, {}, clear=True):
                self.assertEqual((st.workspace(str(wt)), st.workspace(f"{d}/.zeron/worktrees/gone/x")), ("real-repo", "gone"))
            self.assertEqual(st.unworktree(f"{h}/r/.claude/worktrees/w/mh"), f"{h}/r/mh")
            inner = Path(d, "src/real-repo/tmp/worktrees/task")             # 仓库里的 worktree（用户 11-07：会话留在工作区，分支放 tmp）
            inner.mkdir(parents=True)
            (inner / ".git").write_text(f"gitdir: {d}/src/real-repo/.git/worktrees/task\n")
            self.assertEqual(st.worktree_main(inner), f"{d}/src/real-repo")
            with mock.patch.dict(st.WORKSPACE_DIRS, {}, clear=True):           # 会话 cwd 落在里面也算回主仓库，删了也一样
                self.assertEqual((st.workspace(str(inner)), st.workspace(f"{h}/r/tmp/worktrees/gone")), ("real-repo", "r"))
            self.assertEqual(st.unworktree(f"{inner}/mh/a.py"), f"{d}/src/real-repo/mh/a.py")
            self.assertIsNone(st.worktree_main(Path(d, "src")))                # 不是 worktree
            with mock.patch.dict(st.WORKSPACE_DIRS, dirs, clear=True):               # 换名按这台机器的映射；公开包里没有映射，自带一份
                self.assertEqual([st.canonical(w) for w in ("mobile-ui", "memory-system", ".dsh", "dsh", "x")],
                                 ["dsh", ".memory", "dsh", "dsh", "x"])
            home = Path(d, "u")
            repo = home / "my-repo"
            (repo / ".git").mkdir(parents=True)
            (repo / "sub/dir").mkdir(parents=True)
            proj = home / "projects"
            (proj / "alpha/src").mkdir(parents=True)
            (proj / "beta/core/.git").mkdir(parents=True)                      # 工作区里放几个仓库（用户 11-24）
            (proj / "beta/ime/src").mkdir(parents=True)
            (proj / "beta/ime/.git").mkdir()
            with mock.patch.dict(st.WORKSPACE_DIRS, {}, clear=True), mock.patch.object(Path, "home", lambda: home), \
                    mock.patch.object(st.instance, "PROJECTS", proj), mock.patch.dict(st.MANAGING, {"u": str(home), "projects": str(proj)}, clear=True):
                self.assertEqual(st.workspace(str(repo / "sub/dir")), "my-repo")
                self.assertEqual(st.workspace(str(proj / "alpha/src")), "alpha")
                self.assertEqual([st.workspace(str(proj / x)) for x in ("beta", "beta/core", "beta/ime/src")], ["beta"] * 3)
                self.assertEqual(st.project_workspace(str(proj / "beta/ime/src/a.rs")), "beta")
                self.assertEqual(st.project_workspace(str(repo / "sub/dir/a.py")), "my-repo")
                self.assertEqual(st.project_workspace(str(proj / "alpha/src/b.py")), "alpha")
                self.assertEqual(st.project_workspace("/dev/null"), "")
                self.assertEqual(st.project_workspace("/etc/hosts"), "")
                self.assertEqual(st.project_workspace(str(home / ".ssh/config")), "")
                self.assertEqual(st.project_workspace(str(home)), "")

    def test_worktree_uncertain(self):
        """Zeron 的 worktree 删了才算不确定；tmp/.claude 按路径能算回仓库（2026-11-13）。"""
        with tempfile.TemporaryDirectory() as d:
            live = Path(d, ".zeron/worktrees/proj/aspen")
            live.mkdir(parents=True)
            (live / ".git").write_text(f"gitdir: {d}/repo/.git/worktrees/aspen\n")
            self.assertFalse(st.worktree_uncertain(str(live)))
            self.assertTrue(st.worktree_uncertain(f"{d}/.zeron/worktrees/proj/gone"))
            self.assertFalse(st.worktree_uncertain(f"{d}/repo/tmp/worktrees/gone"))
            self.assertFalse(st.worktree_uncertain(f"{d}/repo/.claude/worktrees/gone"))
            self.assertFalse(st.worktree_uncertain(""))

    def test_worktree_remembered(self):
        """采集时 worktree 还在就记下主仓库；删了以后照记录算回、不再算不确定（2026-11-18）。"""
        with tempfile.TemporaryDirectory() as d, mock.patch.object(st, "DEFAULT_DB", Path(d, "engram.db")):
            wt = Path(d, ".zeron/worktrees/proj/willow")
            wt.mkdir(parents=True)
            (wt / ".git").write_text(f"gitdir: {d}/src/real-repo/.git/worktrees/willow\n")
            conn = connect(st.DEFAULT_DB)
            st.remember_worktree(conn, f"{wt}/sub")
            st.remember_worktree(conn, f"{d}/.zeron/worktrees/proj/never")          # 没见过还在的：不记
            st.remember_worktree(conn, f"{d}/repo/tmp/worktrees/x")                  # 不是 Zeron 的：不记
            conn.commit()
            self.assertEqual([tuple(r)[:2] for r in conn.execute("SELECT root, main FROM worktree_repo")],
                             [(str(wt), f"{d}/src/real-repo")])
            conn.close()
            (wt / ".git").unlink()
            wt.rmdir()
            st._zeron_main.cache_clear()
            self.assertFalse(st.worktree_uncertain(str(wt)))
            self.assertEqual(st.unworktree(f"{wt}/mh"), f"{d}/src/real-repo/mh")
            self.assertTrue(st.worktree_uncertain(f"{d}/.zeron/worktrees/proj/never"))
            st._zeron_main.cache_clear()

    def test_delete_sessions(self):
        """删除（2026-10-22）：只属于这段会话的发生和 Claim 删掉，混着别的会话的留下；删除留记录，触发器装回去。"""
        from .delete import deleted, delete_sessions
        c, op = self.conn, operator(self.conn, "t", "observe", "observer")
        turns = {}
        for ses in ("a", "b"):
            sid = occurrence(c, "session", op)
            c.execute("INSERT INTO session_detail(occurrence,source,session,file,kind,parent,cwd,model,title)"
                      " VALUES(?,?,?,?,?,?,?,?,?)", (sid, "claude", ses, NA, "user", NA, "/w", NA, NA))
            c.execute("INSERT INTO turn_text VALUES(?,?,?,?,?,?,?)", (f"t{ses}", "u", "a", "[]", "[]", "[]", st.now()))
            turns[ses] = occurrence(c, "turn", op, parent=sid)
            c.execute("INSERT INTO turn_detail(occurrence,text,source,session,ordinal,closed,ending,prev,address,"
                      "origin,host_kind) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      (turns[ses], f"t{ses}", "claude", ses, 0, 1, "normal", NA, "[]", "human", "chat"))
        act = occurrence(c, "act", op, inputs={"turn": [turns["a"]]}, outcome="ok")
        c.execute("INSERT INTO event(born, idx, turn, text, mode, qualifier, speaker, segments, unresolved)"
                  " VALUES(?,0,?,'x',?,?,?,'[]','[]')", (act, turns["a"], UNKNOWN, UNKNOWN, UNKNOWN))
        batch = occurrence(c, "act", op, inputs={"turn": [turns["a"], turns["b"]]}, outcome="ok")
        c.commit()
        did = delete_sessions(c, [("claude", "a")], "测试会话")
        self.assertIsNone(c.execute("SELECT 1 FROM session_detail WHERE session='a'").fetchone())
        self.assertIsNone(c.execute("SELECT 1 FROM turn_text WHERE id='ta'").fetchone())
        self.assertEqual(c.execute("SELECT COUNT(*) FROM event").fetchone()[0], 0)
        self.assertIsNone(c.execute("SELECT 1 FROM occurrence WHERE id=?", (act,)).fetchone())
        self.assertIsNotNone(c.execute("SELECT 1 FROM occurrence WHERE id=?", (batch,)).fetchone())   # 混着 b，留下
        self.assertIsNotNone(c.execute("SELECT 1 FROM session_detail WHERE session='b'").fetchone())
        gone_sessions, gone = deleted(c)
        self.assertEqual(gone_sessions, {("claude", "a")})
        self.assertIn(turns["a"], gone["occurrence"])
        self.assertEqual(c.execute("SELECT role FROM occurrence WHERE id=?", (did,)).fetchone()[0], "deletion")
        with self.assertRaises(sqlite3.IntegrityError):                # 触发器装回去了
            c.execute("DELETE FROM occurrence")

    def test_delete_keeps_line_others_hang_on(self):
        """11-10 删无头会话：它起的线 L15 上还挂着三段巡检会话的话题，线和它们的挂线被一起删了。别人还挂着的线留下。"""
        from .delete import delete_sessions
        c, op = self.conn, operator(self.conn, "t", "form", "former")
        acts = {}
        for ses in ("a", "b"):
            sid = occurrence(c, "session", op)
            c.execute("INSERT INTO session_detail(occurrence,source,session,file,kind,parent,cwd,model,title)"
                      " VALUES(?,?,?,?,?,?,?,?,?)", (sid, "claude", ses, NA, "user", NA, "/w", NA, NA))
            c.execute("INSERT INTO turn_text VALUES(?,?,?,?,?,?,?)", (f"t{ses}", "u", "a", "[]", "[]", "[]", st.now()))
            turn = occurrence(c, "turn", op, parent=sid)
            c.execute("INSERT INTO turn_detail(occurrence,text,source,session,ordinal,closed,ending,prev,address,"
                      "origin,host_kind) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      (turn, f"t{ses}", "claude", ses, 0, 1, "normal", NA, "[]", "human", "chat"))
            acts[ses] = occurrence(c, "act", op, inputs={"turn": [turn]}, outcome="ok")
            c.execute("INSERT INTO session_entry(born,record,source,session,name,topic,stops,words,unresolved)"
                      " VALUES(?,?,?,?,?,?,'[]','{}','[]')", (acts[ses], acts[ses], "claude", ses, ses, ses))
        ea, eb = (c.execute("SELECT id FROM session_entry WHERE session=?", (s,)).fetchone()[0] for s in "ab")
        c.execute("INSERT INTO topic_line(born,name,workspace,node,parent,\"from\") VALUES(?,?,?,?,?,'[]')",
                  (acts["a"], "巡检", "w", NA, NA))
        line = c.execute("SELECT id FROM topic_line").fetchone()[0]
        for ses, e in (("a", ea), ("b", eb)):
            c.execute("INSERT INTO attachment(born,entry,line,why) VALUES(?,?,?,'')", (acts[ses], e, line))
        c.commit()
        delete_sessions(c, [("claude", "a")], "测试会话")
        self.assertIsNotNone(c.execute("SELECT 1 FROM topic_line WHERE id=?", (line,)).fetchone())
        self.assertEqual([r[0] for r in c.execute("SELECT entry FROM attachment")], [eb])

    def test_append_only(self):
        op = operator(self.conn, "t", "observe", "observer")
        act = occurrence(self.conn, "act", op, outcome="ok")
        self.conn.execute("INSERT INTO event(born, idx, turn, text, mode, qualifier, speaker, segments, unresolved)"
                          " VALUES(?,0,?,'x',?,?,?,'[]','[]')", (act, NA, UNKNOWN, UNKNOWN, UNKNOWN))
        for sql in ("UPDATE event SET text='y'", "DELETE FROM event", "UPDATE occurrence SET outcome='timeout'",
                    "UPDATE operator SET model='m'"):
            with self.assertRaises(sqlite3.IntegrityError, msg=sql):
                self.conn.execute(sql)
        with self.assertRaises(sqlite3.IntegrityError):     # 不用 NULL
            self.conn.execute("INSERT INTO judgment(born, idx, text) VALUES(1, 0, 'x')")

    def test_request(self):
        """申请（2026-10-19）：只写给直接相邻的一层，主会话除外；处理由 inputs 里带它的 act 推出。"""
        from . import main_operator, request, requests
        me = main_operator(self.conn, "m")
        op = operator(self.conn, "f", "form", "former")
        with self.assertRaises(ValueError):
            request(self.conn, "observe", "cognize", {"event": [1]}, "隔层", op)          # 隔层不传
        with self.assertRaises(ValueError):
            request(self.conn, "main", "form", {"form_record": [1]}, " ", me)            # 没写理由
        rid = request(self.conn, "main", "form", {"form_record": [1, 2]}, "一段会话被切成两份", me, cause="manual")
        self.assertEqual([(r["id"], r["state"]) for r in requests(self.conn, "form")], [(rid, "open")])
        occurrence(self.conn, "act", op, outcome="timeout", inputs={"request": [rid]})
        self.assertEqual(requests(self.conn, "form")[0]["state"], "failed")              # 只失败过：仍要处理
        occurrence(self.conn, "act", op, outcome="ok", inputs={"request": [rid], "event": [3]})
        self.assertEqual(requests(self.conn, "form"), [])
        self.assertEqual(requests(self.conn, "form", "handled")[0]["inputs"], {"form_record": [1, 2]})
        self.assertEqual(requests(self.conn, "observe", "all"), [])

    def test_scope_and_migrate_event(self):
        """点名申请、范围申请按 inputs 分（2026-10-21）；旧库的 event 没有 relations 列，连上时补上，旧行是 []。"""
        from . import scope
        self.assertEqual((scope({"event": [1]}), scope({"session": [2]}), scope({"session": [2], "event": []})),
                         ("named", "range", "range"))
        db = self.dir / "old-event.db"
        c = sqlite3.connect(db)
        c.execute("CREATE TABLE event(id INTEGER PRIMARY KEY, born INTEGER NOT NULL, idx INTEGER NOT NULL, turn INTEGER NOT NULL, "
                  "text TEXT NOT NULL, mode TEXT NOT NULL, qualifier TEXT NOT NULL, speaker TEXT NOT NULL, "
                  "segments TEXT NOT NULL, unresolved TEXT NOT NULL)")
        c.execute("INSERT INTO event VALUES(1,1,0,1,'x','m','','s','[]','[]')")
        c.commit()
        c.close()
        conn = connect(db)
        self.assertEqual(conn.execute("SELECT relations FROM event").fetchone()[0], "[]")

    def test_migrate_request(self):
        """旧的 request_detail 带 target 列：空表删掉重建；有数据就停下。"""
        db = self.dir / "old.db"
        c = sqlite3.connect(db)
        c.execute("CREATE TABLE request_detail(occurrence INTEGER PRIMARY KEY, from_process TEXT NOT NULL, "
                  "to_process TEXT NOT NULL, reason TEXT NOT NULL, target TEXT NOT NULL)")
        c.commit()
        c.close()
        conn = connect(db)
        self.assertNotIn("target", [r[1] for r in conn.execute("PRAGMA table_info(request_detail)")])
        conn.close()
        db2 = self.dir / "old2.db"
        c = sqlite3.connect(db2)
        c.execute("CREATE TABLE request_detail(occurrence INTEGER PRIMARY KEY, from_process TEXT NOT NULL, "
                  "to_process TEXT NOT NULL, reason TEXT NOT NULL, target TEXT NOT NULL)")
        c.execute("INSERT INTO request_detail VALUES(1,'form','observe','x','y')")
        c.commit()
        c.close()
        with self.assertRaises(RuntimeError):
            connect(db2)

    def test_outcomes_and_blocks(self):
        from . import outcome, blocks
        self.assertEqual(outcome(None)[0], "ok")
        self.assertEqual(outcome("TimeoutExpired(['x'], 9)")[0], "timeout")
        self.assertEqual(outcome("HTTP 429 Too Many Requests")[0], "env_error")
        for error in ("HTTP 500 Internal Server Error", "HTTP Error 504: Gateway Timeout", "unexpected status 500 Internal Server Error"):
            self.assertEqual(outcome(error)[0], "env_error")
            self.assertFalse(st.counted("content_error", error))
        self.assertTrue(st.counted("content_error", "回答超过 500 字"))
        self.assertEqual(outcome("RuntimeError('codex exec 失败（1）：Selected model is at capacity. "
                                 "Please try a different model.')")[0], "env_error")
        self.assertEqual(outcome("RuntimeError('codex exec 失败（1）：ERROR codex_models_manager::manager: failed to refresh "
                                 "available models: request timed out\\nYou’ve hit your usage limit.')")[0], "env_error")
        # 2026-10-17 ark 周额度用完（阶段 B 的实验里遇到）：不计失败，休眠后再试
        self.assertEqual(outcome("RuntimeError('dsh web 没有正常结束：{\\'kind\\': \\'error\\', \\'error\\': {\\'message\\': "
                                 "\\'429: {\"code\":\"AccountQuotaExceeded\",\"message\":\"You have exceeded the weekly usage quota.\"}"
                                 "\\', \\'code\\': \\'RATE_LIMIT\\'}}')")[0], "env_error")
        # 2026-11-06：dsh 实例目录被删，bwrap 找不到程序目录，是环境不是内容
        self.assertEqual(outcome("RuntimeError(\"dsh web 没有起来：bwrap: Can't find source path /x/env-next: No such file or directory\\n\")")[0], "env_error")
        # 2026-11-11：claude -p 刷新令牌失败，认证是环境；当时记成 content_error 的，按现在的规则不再计次
        auth = "RuntimeError('claude -p 失败（1）：Failed to authenticate: OAuth session expired and could not be refreshed')"
        self.assertEqual(outcome(auth)[0], "env_error")
        self.assertFalse(st.counted("content_error", auth))
        for transport in ("URLError(SSLEOFError(8, 'EOF occurred in violation of protocol'))",
                          "IncompleteRead(0 bytes read)"):
            self.assertEqual(outcome(transport)[0], "env_error")
            self.assertFalse(st.counted("content_error", transport))
        self.assertTrue(st.counted("content_error", "content_error: 没有解析出事件，也没写“无”"))
        self.assertFalse(st.counted("env_error", "HTTP 429"))
        self.assertEqual(outcome("finish_reason: content_filter")[0], "filtered")
        self.assertEqual(outcome("解析失败")[0], "content_error")
        self.assertEqual(st.restyle("合并成一句「引用：三个风险」，写进「文件：docs/a.md」，名字「dsh」不动"),
                         "合并成一句『引用：三个风险』，写进『文件：docs/a.md』，名字「dsh」不动")
        self.assertEqual(st.restyle("已经是『引用：甲』"), "已经是『引用：甲』")
        table, text = blocks.number({"user": "问一句\n\n再问", "assistant": "# 标题\n答", "commentary": ["先看看"]})
        self.assertEqual(list(table), ["U1", "U2", "A1", "A2", "A3"])
        self.assertEqual((table["A1"], table["A2"]), ("先看看", "# 标题"))
        self.assertIn("A1–A1 是过程中的话", text)


if __name__ == "__main__":
    unittest.main()
