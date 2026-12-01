"""采集来源：各宿主的会话文件 → 归一化的会话和轮次（turn.py 的 Session、Turn）。纯程序，不调用模型。

每个来源一个模块，给 files()（要看哪些文件）和 parse(path)（一个文件 → (会话, 轮次)）。
一个文件里有几个会话的来源（开关记录）给 parse_all(path) → [(会话, 轮次)…]。

新会话先等一等：会话开始不满 FRESH 就不收，也不标记文件，下一轮再看。测试、误开的会话被删掉时，
采集还没碰过它，就不会被引进来（2026-10-13）。会话开始时间认不出的照常收。

末轮等会话告一段落再收（2026-12-01）：宿主还在写的会话（模块标 LIVE），文件静下来满 idle(来源) 才收最后一轮，之前不标记文件、
下一轮再看。来源写了结束标记的轮还可能接着长（后台任务回来、定时唤醒），收早了后面的进不来（原文只追加，同一位置不改写）。
mh 是 SSD 层，多等几个小时不算问题。
"""
from datetime import datetime, timedelta, timezone

from . import agy, chatgpt, claude, codex, dsh, switch
from ...store import instance

SOURCES = {"codex": codex, "dsh": dsh, "claude": claude, "agy": agy, "switch": switch, "chatgpt": chatgpt}
FRESH = timedelta(minutes=30)     # 会话开始满这么久才收；0 = 不等（2026-10-13；10-16 由 10 分钟改 30，留出对照实验删掉“关”那一份的时间）


# 会话停多久算告一段落（秒）：Claude Code 1 小时（它的缓存时长），其余 2 小时，各加 5 分钟冗余（2026-12-01：正好卡着整点回来的、
# 定时唤醒最长一小时的，别落在边上）；实例配置 [observe.idle_minutes] 改。采集收末轮、observe 预览都按它；超过了还接着做算新的一段
IDLE = {"claude": 65 * 60}
IDLE_DEFAULT = 125 * 60


def idle_limits(minutes):
    """实例配置 [observe.idle_minutes]（来源 → 分钟，default 管没点名的）盖在缺省上 → (按来源的秒数, 缺省秒数)。"""
    by = {**IDLE, **{k: int(v * 60) for k, v in minutes.items() if k != "default"}}
    return by, int(minutes["default"] * 60) if "default" in minutes else IDLE_DEFAULT


IDLE, IDLE_DEFAULT = idle_limits(instance.IDLE_MINUTES)


def quiet(source, mtime, now):
    """会话文件最后一次写入到现在，满没满这个来源的告一段落时长。"""
    return now.timestamp() - mtime >= IDLE.get(source, IDLE_DEFAULT)


def _time(text):
    """来源记下的会话开始时间；认不出（空、格式不认）返回 None。"""
    try:
        t = datetime.fromisoformat((text or "").replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except (ValueError, AttributeError):
        return None


def young(session, now, fresh=FRESH):
    """这个会话是不是还没到收进来的时间（开始不满 fresh）。时间认不出的不算新。"""
    started = _time(session.started)
    return bool(fresh) and started is not None and now - started < fresh
