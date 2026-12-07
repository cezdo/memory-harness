"""内核态（/mhcore，2026-10-24）：内核（core.md）默认只读（用户态），用户用命令临时提权，这一轮是内核态。

- 提权：UserPromptSubmit 认出整条消息以 /mhcore（codex $mhcore）开头、后面跟着要求，开窗口、记日志、补一句上下文，不拦输入；
- 窗口：这一轮结束（Stop）关；下一次输入、超过 WINDOW 秒也关；
- 拦：PreToolUse 看编辑类工具，目标是源文件又不在窗口里就拒绝；Bash 这类不解析，交给比对；
- 记：PostToolUse 每次比对源文件和快照，变了就记 edit（窗口里）或 unlogged（窗口外，谁发现的记在 found_by）。
日志是数据目录的 kernel-log.jsonl，只追加。钩子要轻（每次调工具都跑），只用标准库；出错放行，见 hook.py。
读日志照 Linux 的内核日志（dmesg，2026-10-30）：一条一行、前缀固定（编号、时刻、级别、谁、种类、会话、摘要），按级别筛，
连着的同类折成一行；diff、哈希留在原件里，按编号展开（view、detail）。grant 的原话、edit 那一轮本来就在宿主的会话记录里，
采集已经收进库，日志不再收一遍。
设计见 design/engram/elevate/设计.md（2026-11-13 从 Synapse 搬来：core.md 是正本，改它的门归 Engram）。
"""
import difflib
import fcntl
import hashlib
import json
import re
import shlex
import shutil
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
WINDOW = 30 * 60                     # 窗口最长多久（秒）：Stop 丢了的兜底
EDIT_TOOLS = re.compile(r"(Edit|Write|MultiEdit|NotebookEdit|apply_patch|edit_file|write_file|replace_file_content|write_to_file|multi_replace_file_content)")
_RAW = re.compile(r"[/$]mhcore(?:\s+(.*))?", re.S)
_CLAUDE = re.compile(r"<command-name>\s*/mhcore\s*</command-name>.*?(?:<command-args>(.*?)</command-args>|$)", re.S)
_USER_REQUEST = re.compile(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", re.S)
_INJECTED = re.compile(r"<memory-harness>.*?</memory-harness>\s*", re.S)

GRANTED = ("〔内核态〕这一轮由用户用 /mhcore 临时提权：可以改内核（core.md）{path}。"
           "只改要求涉及的句子，改完告诉用户改了哪句（改前、改后）；这一轮结束回到用户态，改动由程序记进内核日志。")
USAGE = "memory-harness：/mhcore 后面要写要求，如“/mhcore 接下来优先把称呼改成示例用户”。"
DENIED = ("内核（core.md）在用户态下只读（{path}）。要改请用户用 /mhcore <要求> 临时提权；"
          "或者先把想改的句子写给用户看。")


LEVELS = ("info", "notice", "warn")
LEVEL = {"baseline": "info", "close": "info", "grant": "notice", "edit": "notice", "unlogged": "warn"}
WHO = {"grant": "用户", "edit": "我"}          # 其余是程序记的：基线、关窗，窗口外的改动（不知道是谁改的）
SUMMARY = 40                                  # 原话、理由在一行里最多几个字


def records(log):
    """日志 → [(编号, 记录)]，编号是行号（从 1 起），坏行跳过。读不到就是空。"""
    out = []
    try:
        with open(log, encoding="utf-8") as f:
            for n, line in enumerate(f, 1):
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if isinstance(d, dict) and d.get("kind") in LEVEL:
                    out.append((n, d))
    except OSError:
        pass
    return out


def _local(t):
    try:
        return datetime.fromisoformat(t).astimezone()
    except (TypeError, ValueError):
        return None


def _churn(diff):
    lines = (diff or "").splitlines()
    add = sum(1 for x in lines if x.startswith("+") and not x.startswith("+++"))
    rm = sum(1 for x in lines if x.startswith("-") and not x.startswith("---"))
    return f"+{add}-{rm}"


def _cut(text, n=SUMMARY):
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n] + "…"


def _key(d):
    """折叠用：种类、宿主、会话都一样的连着几条折成一行。窗口外的改动按发现它的会话算。"""
    by = d.get("found_by") or d
    return d["kind"], by.get("host", ""), by.get("session", "")


def _summary(d, folded=False):
    """一行的摘要。折起来的几条改动各改各的，行数加起来没有意义，只写工具。"""
    k = d["kind"]
    churn = "" if folded else _churn(d.get("diff")) + " "
    if k == "grant":
        return _cut(d.get("prompt"))
    if k == "edit":
        return f"{churn}{d.get('tool') or ''}".strip()
    if k == "unlogged":           # 10-24 早先几条把发现者写在顶层
        by = d.get("found_by") or d
        return f"{churn}{by.get('tool') or '比对'} 之后发现"
    if k == "close":
        return _cut(d.get("why"))
    return f"快照 {d.get('after', '')}"


def view(log, level="notice", since=None):
    """dmesg 式的行：只给 level 及以上的，since（带时区的 datetime）以后的；连着的同类折成一行，写 ×N 和时段。"""
    floor = LEVELS.index(level)
    got = [(n, d) for n, d in records(log) if LEVELS.index(LEVEL[d["kind"]]) >= floor
           and (since is None or (_local(d.get("time")) or since) >= since)]
    runs = []
    for n, d in got:
        if runs and _key(runs[-1][-1][1]) == _key(d):
            runs[-1].append((n, d))
        else:
            runs.append([(n, d)])
    out = []
    for run in runs:
        (n, d), last = run[0], run[-1][1]
        t, t2 = _local(d.get("time")), _local(last.get("time"))
        when = f"{t:%m-%d %H:%M}" if t else "?"
        if len(run) > 1 and t2:
            when += f"–{t2:%H:%M}" if t and t2.date() == t.date() else f"–{t2:%m-%d %H:%M}"
        _, host, ses = _key(d)
        where = f"{host}:{ses[:8]}" if host or ses else "-"
        more = f" ×{len(run)}（#{n}–#{run[-1][0]}）" if len(run) > 1 else ""
        out.append(f"#{n} {when} {LEVEL[d['kind']]} {WHO.get(d['kind'], '程序')} {d['kind']} {where} {_summary(d, len(run) > 1)}{more}")
    return out


def detail(log, n):
    """按编号展开一条：原件全部字段，diff 原样。"""
    for i, d in records(log):
        if i == n:
            diff = d.pop("diff", None)
            head = json.dumps(d, ensure_ascii=False, indent=1)
            return head + ("\n" + diff if diff else "")
    raise ValueError(f"内核日志里没有 #{n}")


class Kernel:
    """一份源文件和它在数据目录里的状态：日志、快照、各会话的窗口。"""

    def __init__(self, path, home):
        self.path, self.home = Path(path), Path(home)
        self.log = self.home / "kernel-log.jsonl"
        self.state = self.home / "kernel"
        self.last = self.state / "last.md"

    # —— 记录 ——
    def note(self, kind, host="", session="", **more):
        self.home.mkdir(parents=True, exist_ok=True)
        rec = {"time": datetime.now(timezone.utc).isoformat(), "kind": kind, "host": host, "session": session, **more}
        with open(self.log, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec

    @contextmanager
    def lock(self):
        self.state.mkdir(parents=True, exist_ok=True)
        with open(self.state / ".lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    # —— 窗口 ——
    def _window(self, host, session):
        return self.state / "open" / f"{host}-{re.sub(r'[^A-Za-z0-9_.-]', '_', session or 'unknown')}.json"

    def opened(self, host, session, now=None):
        w = self._window(host, session)
        try:
            d = json.loads(w.read_text())
        except (OSError, ValueError):
            return None
        if (now or time.time()) - d.get("at", 0) > WINDOW:
            return None
        return d

    def open(self, host, session, prompt, cwd=""):
        w = self._window(host, session)
        w.parent.mkdir(parents=True, exist_ok=True)
        w.write_text(json.dumps({"at": time.time(), "prompt": prompt}, ensure_ascii=False))
        self.note("grant", host, session, cwd=cwd, prompt=prompt, file=str(self.path))

    def close(self, host, session, why):
        w = self._window(host, session)
        if w.exists():
            w.unlink()
            self.note("close", host, session, why=why)

    # —— 比对 ——
    def _text(self):
        try:
            return self.path.read_text()
        except OSError:
            return None

    def compare(self, host="", session="", tool="", cwd=""):
        """源文件和快照不一样就记一条、更新快照；返回记下的那条或 None。"""
        with self.lock():
            now = self._text()
            if now is None:
                return None
            try:
                before = self.last.read_text()
            except OSError:
                before = None
            if before == now:
                return None
            shutil.copyfile(self.path, self.last)
            sha = lambda s: hashlib.sha256(s.encode()).hexdigest()[:16]
            if before is None:
                return self.note("baseline", host, session, file=str(self.path), after=sha(now))
            diff = "".join(difflib.unified_diff(before.splitlines(True), now.splitlines(True), "改前", "改后", n=1))
            change = dict(file=str(self.path), before=sha(before), after=sha(now), diff=diff)
            if self.opened(host, session):
                return self.note("edit", host, session, cwd=cwd, tool=tool, **change)
            # 窗口外的改动不知道是谁改的（Bash、编辑器、别的宿主）；顶层不写宿主、会话，免得读成发现者改的
            return self.note("unlogged", found_by=dict(host=host, session=session, tool=tool, cwd=cwd), **change)

    def targets(self, tool_input, cwd=""):
        """编辑类工具的参数里有没有指向源文件的路径（Claude Code 的 file_path、codex apply_patch 补丁里的文件行）。"""
        text = tool_input if isinstance(tool_input, str) else json.dumps(tool_input, ensure_ascii=False)
        me = self.path.resolve()
        for m in re.findall(r"[^\s\"'\\:]*" + re.escape(self.path.name), text):
            p = Path(m).expanduser()
            if not p.is_absolute():
                p = Path(cwd or ".") / p
            try:
                if p.resolve() == me:
                    return True
            except OSError:
                continue
        return False


def request(prompt):
    """这条输入是不是 /mhcore：是就返回要求（可能是空串），不是返回 None。只认整条消息以命令开头的写法。"""
    u = (prompt or "").strip()
    if u.startswith("<command-"):
        m = _CLAUDE.search(u)
        return None if not m else (m.group(1) or "").strip()
    m = _RAW.fullmatch(u)
    return None if not m else (m.group(1) or "").strip()


def _extract_user(text):
    s = text or ""
    m = _USER_REQUEST.search(s)
    return _INJECTED.sub("", m.group(1) if m else s).strip()


def _is_acp(path):
    """同 synapse/hosts/agy.is_acp（内核态的钩子只 import 标准库）。"""
    p = Path(path or "")
    return p.suffix == ".db" or (p.parent.name == "conversations" and p.suffix != ".jsonl")


def _agy_first_invocation(d):
    path = d.get("transcriptPath") or d.get("transcript_path") or ""
    if path:
        p = Path(path)
        target = None
        if _is_acp(p):
            cid = d.get("conversationId") or d.get("session_id") or p.stem
            logs = p.parent.parent / "brain" / cid / ".system_generated/logs"
            for name in ("transcript_full.jsonl", "transcript.jsonl"):
                cand = logs / name
                if cand.exists():
                    target = cand
                    break
        else:
            full = p.with_name("transcript_full.jsonl") if p.name == "transcript.jsonl" else p
            target = full if full.exists() else (p if p.exists() else None)
        if target is not None:
            last_user, after = False, False
            try:
                with target.open(encoding="utf-8", errors="replace") as f:
                    for line in f:
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(row, dict):
                            continue
                        t = row.get("type")
                        if t == "USER_INPUT":
                            last_user, after = True, False
                        elif last_user and t in ("PLANNER_RESPONSE", "GENERIC", "RUN_COMMAND", "VIEW_FILE", "CODE_ACTION", "MCP_TOOL"):
                            after = True
                if last_user:
                    return not after
            except OSError:
                pass
    return d.get("invocationNum") in (None, 0, 1)


def handle(kernel, host, event, d):
    """一个钩子事件 → (宿主要的 JSON 或 None, 退出码)。"""
    session = d.get("session_id") or d.get("conversationId") or ""
    cwd = d.get("cwd") or (d.get("workspacePaths") or [""])[0] or ""
    tc = d.get("toolCall") if isinstance(d.get("toolCall"), dict) else {}
    tool = d.get("tool_name") or tc.get("name") or ""
    tool_input = d.get("tool_input") if "tool_input" in d else tc.get("args") or {}
    if event == "prompt":
        if host == "agy" and _is_acp(d.get("transcriptPath") or d.get("transcript_path") or ""):
            return None, 0          # ACP 不给用户原话：/mhcore 由 Zeron 调 acp-prompt 判；在这里会把它刚开的窗口当“下一次输入”关掉
        if host == "agy" and not _agy_first_invocation(d):
            return None, 0
        raw_prompt = d.get("prompt") if "prompt" in d else d.get("lastUserInput")
        want = request(_extract_user(raw_prompt) if host == "agy" else raw_prompt)
        if want is None:
            kernel.close(host, session, "下一次输入")
            return None, 0
        if not want:
            if host == "agy":
                return {"injectSteps": [{"errorMessage": {"userMessage": USAGE}}],
                        "terminationBehavior": "terminate"}, 0
            return {"decision": "block", "reason": USAGE}, 0
        kernel.compare(host, session, cwd=cwd)          # 提权前先把手改的认出来，免得记到这一轮头上
        kernel.open(host, session, want, cwd)
        if host == "agy":
            # 不带 metadata.user_markdown：带了 agy CLI 整条丢掉（2026-11-20 探针，见 synapse/hosts/agy）
            return {"injectSteps": [{"systemMessage": {"systemMessage": GRANTED.format(path=kernel.path)}}]}, 0
        return {"systemMessage": "memory-harness：本轮内核态（/mhcore）",
                "hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                       "additionalContext": GRANTED.format(path=kernel.path)}}, 0
    if event == "pre":
        if EDIT_TOOLS.search(tool) and kernel.targets(tool_input, cwd) and not kernel.opened(host, session):
            if host == "agy":
                return {"decision": "deny", "reason": DENIED.format(path=kernel.path)}, 0
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": DENIED.format(path=kernel.path)}}, 0
        if host == "agy":
            return {"decision": "allow"}, 0
        return None, 0
    if event == "post":
        kernel.compare(host, session, tool, cwd)
        return None, 0
    if event == "stop":
        kernel.compare(host, session, cwd=cwd)
        kernel.close(host, session, "这一轮结束")
        return None, 0
    raise ValueError(f"未知事件 {event}")


# —— 安装 ——
EVENTS = {"UserPromptSubmit": ("prompt", None), "PreToolUse": ("pre", {"claude": "Edit|Write|MultiEdit|NotebookEdit"}),
          "PostToolUse": ("post", None), "Stop": ("stop", None)}
AGY_EVENTS = {"PreInvocation": ("prompt", None),
              "PreToolUse": ("pre", "edit_file|write_file|replace_file_content|write_to_file|multi_replace_file_content"),
              "PostToolUse": ("post", "*"), "Stop": ("stop", None)}


SKILL = HERE.parents[1] / "skills/mhcore"      # 命令和 skill 的源文件（2026-11-13 归 mh/skills/）
OLD = ("mh/synapse/push/elevate/",)             # 搬家前的位置：宿主里指向它的链接、钩子就地换成新的，不并存（11-13）
SCRIPTS = ("mh/engram/elevate/hook.py", "mh/synapse/push/elevate/hook.py")


def _link(src, dst, apply):
    from ...synapse.hosts import link
    return link(src, dst, apply, moved=[o + "/".join(src.parts[-2:]) for o in OLD])      # 搬家前：<模块>/claude|codex/<名字>


def _hooks(path, host, python, apply):
    """把四个事件的钩子加进宿主配置（已经有就不动，别处的写法换掉）；改之前留一份备份。"""
    from ...synapse.hosts import has_hook, read_json_config, repoint, write
    original, data = read_json_config(path)
    hooks = data.setdefault("hooks", {})
    script = shlex.quote(str(HERE / "hook.py"))      # 检出路径可能带空格
    added = []
    for name, (event, matchers) in EVENTS.items():
        groups = hooks.setdefault(name, [])
        command = f"{shlex.quote(python)} -I -S {script} {host} {event}"
        if repoint(groups, SCRIPTS, command):      # 别处的写法就地换
            added.append(f"{name}（换路径）")
        groups[:] = [g for g in groups if g.get("hooks") != []]
        if has_hook([g.get("hooks", []) for g in groups], SCRIPTS, command):
            continue
        g = {"hooks": [{"type": "command", "command": command, "timeout": 5}]}
        if matchers and matchers.get(host):
            g["matcher"] = matchers[host]
        groups.append(g)
        added.append(name)
    if not added:
        return None
    if apply:
        if path.exists():
            shutil.copy2(path, path.with_name(f"{path.name}.bak-mhcore-{datetime.now():%Y%m%d-%H%M%S}"))
        write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", original=original)
    return f"{path}：加 {'、'.join(added)}"


def _agy_hooks(path, python, apply):
    """把四个事件的钩子加进 agy 的 ~/.gemini/config/hooks.json（memory-harness 组）。"""
    from ...synapse.hosts import has_hook, read_json_config, repoint, write
    original, data = read_json_config(path)
    group = data.setdefault("memory-harness", {})
    script = shlex.quote(str(HERE / "hook.py"))
    added = []
    for name, (event, matcher) in AGY_EVENTS.items():
        entries = group.setdefault(name, [])
        cmd = f"{shlex.quote(python)} -I -S {script} agy {event}"
        if repoint([entries] if matcher is None else entries, SCRIPTS, cmd):
            added.append(f"{name}（换路径）")
        if matcher is not None:
            entries[:] = [g for g in entries if g.get("hooks") != []]
        handler = {"type": "command", "command": cmd, "timeout": 5}
        if matcher is None:
            if has_hook([entries], SCRIPTS, cmd):
                continue
            entries.append(handler)
            added.append(name)
        else:
            existing = [g for g in entries if has_hook([g.get("hooks", [])], SCRIPTS, cmd)]
            if existing:
                for g in existing:
                    if name != "PreToolUse" or g.get("matcher") != "edit_file|write_file":
                        continue
                    # 旧版 matcher 只对内核钩子扩展，混在同组的别的钩子保留位置和条件。
                    parts = []
                    for h in g["hooks"]:
                        match = matcher if has_hook([[h]], SCRIPTS, cmd) else g["matcher"]
                        if not parts or parts[-1]["matcher"] != match:
                            parts.append(dict(g, matcher=match, hooks=[]))
                        parts[-1]["hooks"].append(h)
                    i = entries.index(g)
                    entries[i:i + 1] = parts
                    added.append(f"{name}（更新 matcher）")
                continue
            entries.append({"matcher": matcher, "hooks": [handler]})
            added.append(name)
    if not added:
        return None
    if apply:
        if path.exists():
            shutil.copy2(path, path.with_name(f"{path.name}.bak-mhcore-{datetime.now():%Y%m%d-%H%M%S}"))
        write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", original=original)
    return f"{path}：加 {'、'.join(added)}"


def install(home=Path.home(), python=None, apply=False, hosts=("claude", "codex", "agy")):
    """装 Claude Code 命令、codex / agy skill（符号链接到仓库）和各宿主的四个钩子；apply=False 只列要做什么。
    codex 的新钩子要用户在 codex 的 /hooks 里信任一次。dsh 还没接。"""
    if python is None:
        from ...synapse.hosts import python as host_python
        python = host_python()
    each = {"claude": lambda: [_link(SKILL / "claude/mhcore.md", home / ".claude/commands/mhcore.md", apply),
                               _hooks(home / ".claude/settings.json", "claude", python, apply)],
            "codex": lambda: [_link(SKILL / "codex/mhcore", home / ".codex/skills/mhcore", apply),
                              _hooks(home / ".codex/hooks.json", "codex", python, apply)],
            "agy": lambda: [_link(SKILL / "codex/mhcore", home / ".gemini/config/skills/mhcore", apply),
                            _agy_hooks(home / ".gemini/config/hooks.json", python, apply)]}
    done = [x for host in each if host in hosts for x in each[host]()]
    return [x for x in done if x]
