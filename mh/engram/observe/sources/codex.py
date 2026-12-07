"""Codex rollout（~/.codex/sessions、archived_sessions）。"""
import json
import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .turn import Session, Turn
from ...store import HOME

SELF_ROOT = HOME / "codex-self-home"
LIVE = True                     # 宿主还在往里写：末轮等会话告一段落再收（sources 的说明）
ROOTS = [Path.home() / ".codex/sessions", Path.home() / ".codex/archived_sessions",
         SELF_ROOT / "sessions", SELF_ROOT / "archived_sessions"]
KINDS = {"user": "user", "subagent": "subagent", "guardian_review": "review"}

# 宿主注入而非用户输入的块：整块包在一个 <tag>…</tag> 里，或是 AGENTS.md 注入
_WRAPPED = re.compile(r"^\s*<([A-Za-z_][\w-]*)[\s>].*</\1>\s*$", re.S)


# goal 模式（2026-11-06）：用户设的目标记在 thread_goal_updated 事件里，每次开工宿主发一条包在这个标签里的“继续朝目标做”
_GOAL = re.compile(r"^\s*<codex_internal_context source=\"goal\">.*</codex_internal_context>\s*$", re.S)


def copies():
    """宿主目录中实存的每份文件；判空和推送按实体核实。"""
    for root in ROOTS:
        for path in sorted(root.rglob("*.jsonl*")):
            if path.name.endswith((".jsonl", ".jsonl.zst")):
                yield path


def files():
    for path in copies():
        try:
            selected = rollout_path(path)
        except OSError:
            selected = path   # 交给采集逐文件报错，其余文件照常收
        if selected == path:
            yield path


def alternate(path):
    if path.name.endswith(".jsonl.zst"):
        return path.with_suffix("")
    if path.suffix == ".jsonl":
        return path.with_suffix(".jsonl.zst")
    return None


def rollout_path(path):
    """采集、回读和清理共用。只推不删的镜像可能同时有两份，取更新的，等时取明文。"""
    p = Path(path)
    other = alternate(p)
    if other is None:
        return p
    try:
        other_time = other.stat().st_mtime_ns
    except OSError:           # 另一份读不到，仍检查当前候选
        return p
    try:
        current_time = p.stat().st_mtime_ns
    except FileNotFoundError:
        return other
    if other_time > current_time or (other_time == current_time and other.suffix == ".jsonl"):
        return other
    return p


@contextmanager
def open_rollout(path, *, exact=False):
    """按原始行号读 rollout，坏的压缩档必须报错，不能把半份文件当作已经采完。"""
    p = Path(path) if exact else rollout_path(path)
    if p.suffix != ".zst":
        with p.open(encoding="utf-8", errors="replace") as f:
            yield f
        return
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as f:
        result = subprocess.run(["zstd", "-dcq", "--", str(p)], stdout=f, stderr=subprocess.PIPE)
        if result.returncode:
            raise OSError(f"zstd 解压失败（{result.returncode}）：{p}")
        f.seek(0)
        yield f


def _user_text(content):
    parts = []
    for block in content or []:
        text = block.get("text") if isinstance(block, dict) else None
        if not isinstance(text, str):
            continue
        if _WRAPPED.match(text) or text.startswith("# AGENTS.md instructions"):
            continue
        parts.append(text)
    return "\n".join(parts).strip()


def _out_text(content):
    return "\n".join(b.get("text", "") for b in content or []
                     if isinstance(b, dict) and b.get("type") == "output_text").strip()


def parse(path, *, exact=False):
    path = Path(path) if exact else rollout_path(path)
    name = path.with_suffix("") if path.suffix == ".zst" else path
    session = Session("codex", name.stem, str(path))
    turns, cur = [], None
    active_model, native_turn = "", ""
    goal, said = None, None         # 用户设的目标；已经作为用户的话起过一轮的那个目标

    def close():
        if cur is None:
            return
        finals = cur.pop("_final")
        if finals:
            cur["turn"].assistant = finals[-1]
            cur["turn"].commentary += finals[:-1]
        elif cur["legacy_tail"] and not cur["turn"].ending:
            # 旧 rollout 没有 phase，沿用最后一段的读法。明确标为 commentary 的输出始终是过程话。
            cur["turn"].assistant = cur["turn"].commentary.pop()
        turns.append(cur["turn"])

    with open_rollout(path, exact=True) as f:
        for lineno, line in enumerate(f, 1):
            try:
                o = json.loads(line)
            except json.JSONDecodeError:
                continue
            t, p = o.get("type"), o.get("payload") or {}
            if t == "session_meta":
                if session.started:      # fork 文件随后还会带上父会话的 meta，只认第一条
                    continue
                session.session = p.get("id") or session.session
                session.parent = p.get("forked_from_id") or p.get("parent_thread_id") or ""
                session.kind = KINDS.get(p.get("thread_source"), p.get("thread_source") or "user")
                session.cwd = p.get("cwd", "")
                session.started = p.get("timestamp", "")
            elif t == "event_msg" and p.get("type") == "task_started":
                native_turn = p.get("turn_id", "")
            elif t == "turn_context":
                native_turn = p.get("turn_id", native_turn)
                active_model = p.get("model", "")
                session.model = active_model
            elif t == "event_msg" and p.get("type") == "thread_settings_applied":
                active_model = (p.get("thread_settings") or {}).get("model", active_model)
                session.model = active_model
            elif t == "event_msg" and p.get("type") == "thread_goal_updated":
                goal = ((p.get("goal") or {}).get("objective") or "").strip() or goal
            elif t == "event_msg" and p.get("type") in ("task_complete", "turn_aborted") and cur is not None:
                if not p.get("turn_id") or not native_turn or p["turn_id"] == cur["turn_id"]:
                    cur["turn"].closed = True
                    if p["type"] == "turn_aborted":
                        cur["turn"].ending = "aborted"
            elif t == "response_item" and p.get("type") == "message":
                role = p.get("role")
                if role == "user":
                    text = _user_text(p.get("content"))
                    if not text and goal and goal != said and any(
                            _GOAL.match(b.get("text") or "") for b in p.get("content") or [] if isinstance(b, dict)):
                        text, said = goal, goal          # 目标设下后的第一次开工：用户的话是那个目标
                    if not text:
                        continue                         # 之后的“继续朝目标做”是宿主续接，不起新的一轮
                    if cur is not None:
                        cur["turn"].closed = True
                        close()
                    cur = {"turn": Turn(user=text, started=o.get("timestamp", ""),
                                        address={"line": [lineno, lineno]}), "_final": [], "legacy_tail": False, "turn_id": native_turn}
                elif role == "assistant" and cur is not None:
                    if native_turn and cur["turn_id"] != native_turn:   # goal 的原生续接仍归原来的逻辑轮
                        cur["turn_id"] = native_turn
                        cur["turn"].ending, cur["turn"].closed = "", False
                    cur["turn"].note_model(p.get("model") or active_model)
                    text = _out_text(p.get("content"))
                    if text:
                        phase = p.get("phase")
                        cur["legacy_tail"] = phase is None
                        target = cur["_final"] if phase == "final_answer" else cur["turn"].commentary
                        target.append(text)
            elif t == "response_item" and cur is not None and p.get("type") == "reasoning":
                for part in p.get("summary") or []:
                    if isinstance(part, dict) and part.get("type") == "summary_text":
                        summary = part.get("text")
                        if isinstance(summary, str) and summary.strip():
                            cur["turn"].reasoning.append(summary)
            elif t == "response_item" and cur is not None and p.get("type") in (
                    "function_call", "custom_tool_call"):
                cur["turn"].tools.append(p.get("name", "?"))
            elif t == "event_msg" and p.get("type") == "item_completed" and cur is not None \
                    and (p.get("item") or {}).get("type") == "McpToolCall":     # MCP 调用不走 function_call（2026-11-13 查到，之前漏记）
                item = p["item"]
                cur["turn"].tools.append(f"mcp__{item.get('server', '?')}__{item.get('tool', '?')}")
            if cur is not None:
                cur["turn"].address["line"][1] = lineno
    close()
    return session, turns
