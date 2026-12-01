"""shiori / 栞（用户 2026-11-13 定名；2026-11-29 与精读解耦、分两类）：“我”在对话里顺手夹的一枚书签。

- 重要与精读分开（用户 2026-11-29）：精读是 observe 写入 SSD 时的采样粒度，归预览自己判；shiori 不再强绑精读。
- 两种意图（kind）：
  - important（默认）：眼下要紧的定论、纠正或待办，作为 RAM 级的手边备忘在当前工作区手记里保留 DAYS（7）天；
    会话形成话题后自动附上句柄（L:T），过了热窗口自然退回 SSD。
  - wonder：聊到这里冒出好奇或没想完的疑问，眼下不打岔展开，不占白天手记首屏，留给独处醒来（self）时放进“此刻”追问；
    独处醒过一次即自然翻篇。
- 记录追加到数据目录 shiori.jsonl（time, kind, why, source, session, cwd, workspace）；近 DAYS 天内旧式未写进 shiori.jsonl
  的会话日志夹栞（turn_text.tools）照旧兼容读取为 important。
"""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import re
from pathlib import Path

from ..store import HOME

NAME = "shiori"
LOG = HOME / "shiori.jsonl"
DAYS = 7
KINDS = ("important", "wonder")
WHY = re.compile(r'"why"\s*:\s*("(?:[^"\\]|\\.)*")')


def check(kind=None):
    """→ 'important' | 'wonder'；默认 'important'。"""
    k = "important" if kind in (None, "") else str(kind)
    if k not in KINDS:
        raise ValueError(f"kind 是 {' | '.join(KINDS)}（默认 important）")
    return k


def marked(tools):
    """工具名列表（或它的 JSON）里有没有夹栞：Claude、dsh 写 mcp__mh__shiori，codex 采集时补成同样的名字，agy 写 mcp_mh_shiori。"""
    if isinstance(tools, str):
        try:
            tools = json.loads(tools)
        except ValueError:
            return False
    return any(t == NAME or str(t).endswith(("__" + NAME, "_" + NAME)) for t in tools or [])


def why(file, address):
    """从会话日志里这一轮的那几行取夹栞时写的理由；按行号定位的来源才取得到（Claude、Codex、AGY），取不到返回空。"""
    from .sources.codex import open_rollout
    lines = (address or {}).get("line")
    if not file or not lines:
        return ""
    out = []
    try:
        with open_rollout(file) as f:
            for i, line in enumerate(f, 1):
                if i > lines[1]:
                    break
                if i >= lines[0] and NAME in line:
                    out += [json.loads(m) for m in WHY.findall(line) if _ok(m)]
    except OSError:
        return ""
    return next((w for w in out if w.strip()), "")


def _ok(s):
    try:
        json.loads(s)
        return True
    except ValueError:
        return False


def _parse_ts(s):
    if not s or not s[:1].isdigit():
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def record(reason, kind=None, *, session="", host="", cwd="", log=None, now=None):
    """记下一枚栞 → 给主会话的回执。"""
    from ..store import workspace as ws_of
    k = check(kind)
    text = " ".join(str(reason or "").split())
    if not text:
        raise ValueError("why 不能为空")
    at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")
    ws = ws_of(cwd) if cwd else ""
    path = Path(log or LOG)
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"time": at, "kind": k, "why": text, "source": host or "", "session": session or "",
           "cwd": cwd or "", "workspace": ws}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    if k == "wonder":
        return "夹好了：留给独处醒来时自己想。"
    return f"夹好了：手边备忘（手记里保留 {DAYS} 天）。"


def _read_log(log=None):
    path = Path(log or LOG)
    if not path.exists():
        return []
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if isinstance(d, dict) and d.get("why"):
                    out.append(d)
    except OSError:
        return []
    return out


def handle_of(conn, source, session):
    """会话已经形成话题入口时给句柄（L3:T5 或 L?:T5），否则空串。"""
    if conn is None or not source or not session:
        return ""
    try:
        row = conn.execute("SELECT id FROM session_entry WHERE source=? AND session=? ORDER BY id DESC LIMIT 1",
                           (source, session)).fetchone()
        if not row:
            return ""
        eid = row[0]
        att = conn.execute("SELECT line FROM attachment WHERE entry=? ORDER BY id DESC LIMIT 1", (eid,)).fetchone()
        if att:
            from ..form import line_heads
            heads = line_heads(conn, att[0])
            lid = heads[0] if heads else att[0]
            return f"L{lid}:T{eid}"
        return f"L?:T{eid}"
    except Exception:
        return ""


def _off_sessions(conn, pairs):
    if conn is None or not pairs:
        return set()
    try:
        from . import switch, unwatched
        states = switch.states(conn)
        return {k for k, v in states.items() if v == "off"} | unwatched(conn, states, set(pairs))
    except Exception:
        return set()


def recent(conn=None, workspace=None, *, days=DAYS, log=None, now=None):
    """近 days 天内的手边备忘（kind='important'）→ [{time, source, session, workspace, why, handle}]，按时间先后。
    兼容近 days 天内还没写进 shiori.jsonl 的旧式会话日志夹栞。关掉观察的会话不列。"""
    from ..store import workspace as ws_of
    from ..store.instance import unplugged
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = now_utc - timedelta(days=days)
    items = []
    recorded = defaultdict(list)    # 会话日志按轮记工具，shiori.jsonl 按调用记时间和种类
    for d in _read_log(log):
        ts = _parse_ts(d.get("time", ""))
        if not ts or ts < cutoff:
            continue
        src, ses = d.get("source") or "", d.get("session") or ""
        if src and ses:
            recorded[src, ses].append((ts, d["why"]))
        if d.get("kind", "important") != "important":
            continue
        cwd = d.get("cwd") or ""
        if cwd and unplugged(cwd):
            continue
        ws = d.get("workspace") or (ws_of(cwd) if cwd else "")
        if workspace is not None and ws != workspace:
            continue
        items.append({"time": ts.isoformat(timespec="seconds"), "ts": ts, "source": src, "session": ses,
                      "workspace": ws, "why": d["why"]})

    # 兼容 shiori.jsonl 之前只留在会话日志里的夹栞（近 days 天内）
    if conn is not None:
        try:
            rows = conn.execute(
                "SELECT d.source, d.session, d.address, o.started, x.user, x.tools, s.cwd, s.file, next_o.started AS next_start "
                "FROM turn_text x JOIN turn_detail d ON d.text=x.id JOIN occurrence o ON o.id=d.occurrence "
                "JOIN session_detail s ON s.source=d.source AND s.session=d.session "
                "LEFT JOIN turn_detail next_d ON next_d.source=d.source AND next_d.session=d.session AND next_d.ordinal=d.ordinal+1 "
                "LEFT JOIN occurrence next_o ON next_o.id=next_d.occurrence "
                "WHERE x.tools LIKE ? AND o.started >= ? ORDER BY o.started",
                (f"%{NAME}%", cutoff.strftime("%Y-%m-%dT%H:%M:%S"))).fetchall()
            for r in rows:
                if not marked(r["tools"]):
                    continue
                ws = ws_of(r["cwd"])
                if workspace is not None and ws != workspace:
                    continue
                ts = _parse_ts(r["started"])
                if not ts or ts < cutoff:
                    continue
                addr = json.loads(r["address"]) if r["address"] else {}
                w = why(r["file"], addr)
                next_start = _parse_ts(r["next_start"])
                # 正本时间精确到秒；同会话内别轮的旧栞仍要补。能还原理由时也核理由。
                if any(ts.replace(microsecond=0) <= at and (not next_start or at < next_start)
                       and (not w or " ".join(w.split()) == reason)
                       for at, reason in recorded[r["source"], r["session"]]):
                    continue
                w = w or " ".join((r["user"] or "").split())[:60]
                if w:
                    items.append({"time": r["started"], "ts": ts, "source": r["source"], "session": r["session"],
                                  "workspace": ws, "why": w})
        except Exception:
            pass

    off = _off_sessions(conn, [(x["source"], x["session"]) for x in items if x["source"] and x["session"]])
    items = [x for x in items if not (x["source"] and x["session"] and (x["source"], x["session"]) in off)]
    items.sort(key=lambda x: x["ts"])
    out = []
    for x in items:
        x.pop("ts", None)
        x["handle"] = handle_of(conn, x["source"], x["session"])
        out.append(x)
    return out


def wonders(since=None, conn=None, *, log=None):
    """since（datetime 或 ISO 字符串）之后留给独处的念头（kind='wonder'）→ [{time, source, session, workspace, why, handle}]。"""
    from ..store import workspace as ws_of
    since_ts = _parse_ts(since) if isinstance(since, str) else (since.astimezone(timezone.utc) if since else None)
    out = []
    for d in _read_log(log):
        if d.get("kind") != "wonder":
            continue
        ts = _parse_ts(d.get("time", ""))
        if not ts or (since_ts and ts <= since_ts):
            continue
        cwd = d.get("cwd") or ""
        ws = d.get("workspace") or (ws_of(cwd) if cwd else "")
        src, ses = d.get("source") or "", d.get("session") or ""
        out.append({"time": ts.isoformat(timespec="seconds"), "source": src, "session": ses,
                    "workspace": ws, "why": d["why"], "handle": handle_of(conn, src, ses)})
    return out
