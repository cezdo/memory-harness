import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]


class Forward(unittest.TestCase):
    """带原文的钩子在转发之前先按本机名单判目录（2026-12-07，astra 二审第 5 条）：不接 mh 的目录不调 ssh。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        home = self.dir / "home"
        (home / ".config/memory-harness").mkdir(parents=True)
        (home / ".config/memory-harness/forward.toml").write_text('ssh = "server"\n')
        instance = self.dir / "instance.toml"
        instance.write_text('[connect]\nunplugged = ["/bench"]\n')
        bin_ = self.dir / "bin"
        bin_.mkdir()
        self.seen = self.dir / "ssh-stdin"
        ssh = bin_ / "ssh"                         # 假 ssh：记下收到的标准输入，退出码 2（看是否照传）
        ssh.write_text(f"#!/bin/sh\necho $$ > {self.dir / 'ssh-pid'}\ncat > {self.seen}\necho remote\nexit 2\n")
        ssh.chmod(0o755)
        self.env = {"HOME": str(home), "MH_INSTANCE": str(instance), "PATH": f"{bin_}:/usr/bin:/bin",
                    "MH_HOME": str(self.dir / "data"), "MH_DB": str(self.dir / "data/mh.db")}

    def tearDown(self):
        self.tmp.cleanup()

    def run_hook(self, payload, quiet):
        code = ("import sys; sys.path.insert(0, %r)\n"
                "from mh.synapse.hosts import forward\n"
                "import os; sys.stderr.write('pid=%%d' %% os.getpid())\n"
                "forward.maybe(['python3', '-m', 'mh.synapse.push.associate'], quiet=%r)\n"
                "print('local')") % (str(REPO), quiet)
        return subprocess.run([sys.executable, "-c", code], input=json.dumps(payload).encode(), env=self.env,
                              capture_output=True, timeout=30)

    def test_unplugged_prompt_does_not_leave(self):
        for payload in ({"cwd": "/bench/a", "prompt": "机密", "session_id": "s-1"},
                        {"workspacePaths": ["/bench/b"], "prompt": "机密", "conversationId": "c-2"},
                        {"prompt": "认不出目录"}, {"workspacePaths": {"x": 1}, "prompt": "字段不对"}):
            got = self.run_hook(payload, '{"decision":"allow"}')
            self.assertEqual((got.returncode, got.stdout.decode()), (0, '{"decision":"allow"}'), payload)
            self.assertFalse(self.seen.exists())
        marks = Path(self.env["MH_HOME"]) / "unplugged-sessions.txt"
        self.assertEqual([row.split("\t")[0] for row in marks.read_text().splitlines()], ["s-1", "c-2"])          # 会话号记在客户端，推送按它整段不推

    def test_marked_session_stays_after_cd(self):
        """记下的会话后来换了目录（会话里 cd 走）：仍不出（astra 五审）。"""
        self.run_hook({"cwd": "/bench/a", "prompt": "x", "session_id": "s-3"}, "")
        got = self.run_hook({"cwd": "/w", "prompt": "机密", "session_id": "s-3"}, "")
        self.assertEqual(got.returncode, 0)
        self.assertFalse(self.seen.exists())

    def test_removed_rule_releases_session_even_with_other_rules(self):
        config = Path(self.env["MH_INSTANCE"])
        config.write_text('[connect]\nunplugged=["/bench", "/different"]\n')
        self.run_hook({"cwd": "/bench/a", "session_id": "s-3"}, "")
        self.run_hook({"cwd": "/different/b", "session_id": "s-3"}, "")
        config.write_text('[connect]\nunplugged=["/different"]\n')
        self.assertEqual(self.run_hook({"cwd": "/w", "session_id": "s-3"}, "").returncode, 0)
        config.write_text('[connect]\nunplugged=["/other"]\n')
        self.assertEqual(self.run_hook({"cwd": "/bench/a", "session_id": "s-3"}, "").returncode, 2)
        self.assertTrue(self.seen.exists())

    def test_unreadable_marks_hold_hook(self):
        (Path(self.env["MH_HOME"]) / "unplugged-sessions.txt").mkdir(parents=True)
        self.assertEqual(self.run_hook({"cwd": "/w", "session_id": "s-3"}, "").returncode, 0)
        self.assertFalse(self.seen.exists())

    def test_directory_entry_stays_local(self):
        """按目录起的入口（按会话起的 MCP、mh boot）：目录在名单里就不转发，交回入口在本机处理。"""
        code = ("import sys; sys.path.insert(0, %r)\n"
                "from mh.synapse.hosts import forward\n"
                "forward.maybe(['python3', '-m', 'mh.synapse.pull.mcp'], cwd=sys.argv[1])\n"
                "print('local')") % str(REPO)
        for cwd, want in (("/bench/a", "local"), ("/w", "remote")):
            got = subprocess.run([sys.executable, "-c", code, cwd], env=self.env, capture_output=True, timeout=30,
                                 stdin=subprocess.DEVNULL)
            self.assertEqual(got.stdout.decode().strip(), want)

    def test_other_prompt_forwarded_with_stdin_and_exit_code(self):
        payload = {"cwd": "/w", "prompt": "你好"}
        got = self.run_hook(payload, "")
        self.assertEqual((got.returncode, got.stdout.decode().strip()), (2, "remote"))
        self.assertEqual(json.loads(self.seen.read_text()), payload)
        self.assertEqual(got.stderr.decode(), f"pid={(self.dir / 'ssh-pid').read_text().strip()}")   # exec：宿主杀钩子就是杀 ssh

    def test_forwarded_mcp_uses_client_directory(self):
        from unittest.mock import patch
        from . import forward
        client, server = self.dir / "client-project", self.dir / "server-checkout"
        client.mkdir()
        server.mkdir()
        (server / "mh").symlink_to(REPO / "mh", target_is_directory=True)
        cfg = {"ssh": "test-host", "python": sys.executable, "repo": str(server), "relay": str(self.dir / "absent")}
        with patch("os.getcwd", return_value=str(client)):
            command = forward.command(cfg, [sys.executable, "-m", "mh.synapse.pull.mcp"], env={"CLAUDE_CODE_SESSION_ID": "session"})[-1]
        path = Path(self.env["MH_INSTANCE"])
        path.write_text("[connect]\nunplugged=[" + json.dumps(str(server)) + "]\n")
        request = {"id": 1, "method": "tools/call", "params": {"name": "shiori", "arguments": {"why": "合成记录"}}}
        got = subprocess.run(["/bin/sh", "-c", command], input=json.dumps(request) + "\n", env={**self.env, "MH_NO_FORWARD": "1"},
                             text=True, capture_output=True, timeout=30, check=True)
        self.assertFalse(json.loads(got.stdout)["result"].get("isError"))
        note = json.loads((Path(self.env["MH_HOME"]) / "shiori.jsonl").read_text())
        self.assertEqual(note["cwd"], str(client))

    def test_no_forward_config_leaves_stdin_to_entry(self):
        os.remove(Path(self.env["HOME"]) / ".config/memory-harness/forward.toml")
        got = self.run_hook({"cwd": "/bench/a", "prompt": "x"}, "")
        self.assertEqual((got.returncode, got.stdout.decode().strip()), (0, "local"))


if __name__ == "__main__":
    unittest.main()
