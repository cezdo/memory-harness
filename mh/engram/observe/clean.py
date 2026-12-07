"""清理空会话：宿主里打开了却没产生对话的会话（用户 2026-11-06：Orca 里占着位置，影响观感），删掉宿主的原文件。纯程序。

空会话 = mh 从它提取不到东西（2026-11-27）：解析出来没有一轮有“我”的最终回答（observe 只读写出了最终回答的轮次，
label.wanted）。用户说了话、没等到回答的（被打断、报错）也算空（11-06 曾经留着，11-27 改：没产生对话就没必要留）。
只看主会话（kind = user），子代理、审查不动。删之前把原文件重新解析一遍（库里不收末尾没结束的一轮），
再不经解析器看一眼原文里有没有 assistant 的正文（answered），防解析器漏认。
codex 只删 rollout 文件，它自己的线程表（state_5.sqlite）不碰：那是宿主的库，codex 本来就容忍 rollout 不在。最近 AGE 内动过的不删。
不接 mh 的目录（[connect].unplugged）里的会话不判空、不删，服务机、客户端都一样（用户 2026-12-03：不接 mh 就是 mh 不碰）；
客户端推送时也整段跳过，原文件不到服务机（2026-12-07：词典“原文也不收”，之前只是服务机不采集、原件照推）。
自动清理缺省关（实例配置 [observe].clean_empty_sessions，用户 2026-12-03：理论上不能随意碰用户的会话文件）；
手动 `python3 -m mh.engram.observe.clean` 只列出，`--apply` 才删，不看这个开关。宿主还开着（dsh 拿着会话锁、Orca 的标签还在）也照删（用户 11-06：直接删）：Linux 下删掉被打开的文件，
原句柄照样能用；最坏是在那个空标签里再开口时宿主重建文件或报错，刷新即可。删掉的写进数据目录 cleaned.jsonl；库里的会话行不动
（它记的是“有过这么一个会话”），文件以后又被宿主写出来，采集照常收。
"""
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from . import label
from .sources import SOURCES, codex, dsh
from .. import store as st

AGE = 6 * 3600          # 最近这么多秒内动过的不删：可能是刚打开、还没开口的会话
HOSTS = ("claude", "codex", "dsh")
PUSHED = HOSTS + ("agy",)   # 推送时按会话认 unplugged 的来源；agy 的摘要库是全部对话共用的一个文件，没法按会话拆
UNPLUGGED = "\0unplugged"  # 本机判定：会话不接 mh（客户端名单里的会话号，或原件的目录在名单里）：推送跳过，不判空、不删
HOLD = "\0hold"            # 配了 [connect].unplugged 却认不出归属（解析不了、没有目录）：不推、不删，认清了再说
NOT_OURS = (UNPLUGGED, HOLD)
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def pushed(cwd, homes=None):
    """客户端推来的会话（cwd 在 [deploy.clients] 的家目录下）：服务机上那份是镜像，原件在客户端，
    删了下一次推送又补回来（2026-11-27：服务机每小时删同一批客户端推来的空会话，名单越滚越长）。"""
    from ..store import instance
    homes = instance.CLIENT_HOMES if homes is None else homes
    return any(cwd == h or cwd.startswith(h + "/") for h in homes)


def candidates(conn, homes=None):
    """库里的空会话：[(source, session, file)]；客户端推来的、不接 mh 的目录里的不算。"""
    from ..store import instance
    return [(src, sid, f) for src, sid, f, cwd in conn.execute(
        "SELECT s.source, s.session, s.file, s.cwd FROM session_detail s WHERE s.kind='user' AND s.source IN (%s) "
        "AND NOT EXISTS (SELECT 1 FROM turn_detail d JOIN turn_text t ON t.id=d.text "
        "  WHERE d.source=s.source AND d.session=s.session AND t.assistant!='')"
        % ",".join("?" * len(HOSTS)), HOSTS) if not pushed(cwd or "", homes) and not instance.unplugged(cwd or "")]


def empty(turns):
    """解析出来的轮次（含末尾没结束的）里没有一句“我”的最终回答：observe 没有能读的（label.wanted）。"""
    return not any(label.wanted(t.user, t.assistant) for t in turns)


def actual(file):
    """宿主原文件现在在哪：codex 11-03 起把旧 rollout 压成 .jsonl.zst（rollout-migrations），库里记的还是压缩前的路径。"""
    p = codex.rollout_path(file)
    return p if p.is_file() else None


def parse(source, path):
    mod = SOURCES[source]
    if mod is codex:
        return codex.parse(path, exact=True)
    if mod is dsh:
        return dsh.parse(path, strict=True)
    return mod.parse(path)


def raw(path):
    """原文件的文本；.zst、.zstd 先解压。"""
    data = subprocess.run(["zstd", "-dcq", str(path)], capture_output=True, check=True).stdout \
        if path.suffix in (".zst", ".zstd") else path.read_bytes()
    return data.decode("utf-8", errors="replace")


def answered(source, path):
    """独立于轮次解析检查宿主的回答，JSON 字段顺序不影响判断。"""
    for line in raw(path).splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            return True                     # 原文不完整，保留它
        if not isinstance(row, dict):
            return True
        if source == "codex":
            msg = row.get("payload") or row
            if msg.get("role") != "assistant":
                continue
            kind = "output_text"
        elif source == "claude" and row.get("type") == "assistant":
            msg, kind = row.get("message") or row, "text"
        elif source == "dsh" and row.get("type") == "assistant/message":
            data = row.get("data") or {}
            msg, kind = data.get("message") or data, "text"
        else:
            continue
        content = msg.get("content") or []
        if isinstance(content, str) and content.strip():
            return True
        if any(isinstance(block, dict) and block.get("type") == kind and
               isinstance(block.get("text"), str) and block["text"].strip() for block in content):
            return True
    return False


def target(source, file):
    """要删的东西：dsh 是整个会话目录（锁、旧版本日志都在里面）；Claude Code 连同同名目录（工具输出、子代理）；
    agy（只在推送时跳过，不删）是 brain 下的对话目录和 conversations 下同名的库。"""
    p = Path(file)
    if source == "dsh":
        return [p.parent]
    if source == "agy":
        conv = p.parents[2]                                  # brain/<id>/.system_generated/logs/transcript*.jsonl
        convs = conv.parent.parent / "conversations"
        return [conv] + [q for q in convs.glob(f"{conv.name}.*")] + \
            [q for q in (convs / "subagents" / conv.name,) if q.exists()]
    side = p.with_suffix("")
    return [p] + ([side] if source == "claude" and side.is_dir() else [])


def newest(paths):
    def mtime(p):
        if p.is_dir():
            return max([p.stat().st_mtime] + [q.stat().st_mtime for q in p.rglob("*")])
        return p.stat().st_mtime
    return max(mtime(p) for p in paths)


def _old_enough(paths, now, age):
    try:
        return now - newest(paths) >= age
    except OSError:
        return False


def marks():
    """客户端本机记下的不接 mh 的会话号（钩子在转发出口判出来的，hosts/forward.mark）。"""
    from ...synapse.hosts import forward
    return forward.marked()


def marked(path, known):
    """原件路径里带着名单里的会话号（各宿主的文件名、目录名都带会话号）：整段目录名、文件名（去扩展名）
    和其中的 UUID 都比（dsh 的会话号是整个目录名，带前缀）。"""
    if not known:
        return False
    for part in Path(path).parts:
        if part in known or part.split(".")[0] in known or any(u in known for u in UUID.findall(part)):
            return True
    return False


def _cwd(session):
    """会话的目录：只认宿主记下的非空字符串；别的类型、解析器从工具调用猜的（AGY）当没有。"""
    cwd = getattr(session, "cwd", "")
    if getattr(session, "cwd_guessed", False):
        return ""
    return cwd if isinstance(cwd, str) else ""


def _unknown():
    from ..store import instance
    return HOLD if instance.UNPLUGGED else ""


def _verdict(source, path, known=None):
    """本机原件的判定：不接 mh 的 → UNPLUGGED（先看会话号在不在客户端名单，再看原件里的目录，不看主会话还是子代理）；
    配了名单却认不出目录 → HOLD；空主会话 → 会话号；其余 ""。"""
    if marked(path, marks() if known is None else known):
        return UNPLUGGED
    from ..store import instance
    try:
        session, turns = parse(source, path)
    except Exception:                     # 严格解析读不了：判空作罢（不删），归属只要目录，用宽松解析认这一份本身
        try:                              # codex 的宽松解析会换到同名的另一份（压缩前后），这里只读这一份
            session, _ = codex.parse(path, exact=True) if SOURCES[source] is codex else SOURCES[source].parse(path)
        except Exception:
            return _unknown()
        cwd = _cwd(session) if session else ""
        if not cwd:
            return _unknown()
        return UNPLUGGED if instance.unplugged(cwd) else ""
    if not session:
        return _unknown()
    cwd = _cwd(session)
    if not cwd and instance.UNPLUGGED:
        return HOLD
    if instance.unplugged(cwd):
        return UNPLUGGED
    if source in HOSTS and session.kind == "user" and empty(turns) and not answered(source, path):
        return session.session
    return ""


def _empty_file(source, path):
    verdict = _verdict(source, path)
    return "" if verdict in NOT_OURS else verdict


def _file_stamp(source, path):
    """原件的属性：同路径换了文件（哪怕大小、修改时间照旧）也认得出。"""
    stat = path.stat()
    out = [stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size]
    if source == "agy":                     # cwd 在外层库或 .meta 里，transcript 不动也可能变
        sign = getattr(SOURCES["agy"], "signature", None)
        out.append(sign(path) if sign else "")
    return out


def _dsh_versions(directory):
    return {p: _file_stamp("dsh", p) for p in directory.glob("session*.jsonl.zstd")}


def _empty_session(source, path, inspect):
    """推送和清理按同一个范围判。dsh 整目录处理：推送时任一版本认出在不接 mh 的目录里就整目录不推（别的版本坏了、
    版本号认不出也一样）；判空要每个版本都认得、都能确认是同一个空主会话。"""
    if source != "dsh":
        try:
            return inspect(source, path)
        except Exception:                  # 缺失、无法解压或解析：保留原件；配了名单时也不推
            return _unknown()
    found, versions = [], {}
    for p in path.parent.glob("session*.jsonl.zstd"):
        try:
            versions[p] = _file_stamp("dsh", p)
            found.append(inspect(source, p))
        except Exception:
            found.append(None)
    if UNPLUGGED in found:
        return UNPLUGGED
    if (HOLD in found or None in found) and _unknown():
        return HOLD
    if _unknown() and any(p.name not in dsh.VERSIONS for p in versions):
        return HOLD
    if path not in versions or len(versions) != len(found):
        return ""
    if any(p.name not in dsh.VERSIONS for p in versions) or not found[0] or any(f != found[0] for f in found):
        return ""
    try:
        return found[0] if _dsh_versions(path.parent) == versions else ""
    except OSError:
        return ""


def check(source, file, now, age, session=None):
    """回到原件核实要删的整个范围和最近改动时间；对应空主会话时才给路径。"""
    path = actual(file)
    if path is None:
        return None
    paths = target(source, str(path))
    if not _old_enough(paths, now, age):
        return None
    found = _empty_session(source, path, _empty_file)
    if not found or found in NOT_OURS or (session is not None and found != session):
        return None
    return paths if _old_enough(paths, now, age) else None


def _remove(paths, source, session, record):
    Path(record).parent.mkdir(parents=True, exist_ok=True)
    entry = {"at": st.now(), "source": source, "session": session, "paths": [str(p) for p in paths]}
    with open(record, "a", encoding="utf-8") as f:
        f.write(json.dumps(dict(entry, status="planned"), ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
        for p in paths:
            shutil.rmtree(p) if p.is_dir() else p.unlink()
        f.write(json.dumps(dict(entry, status="deleted"), ensure_ascii=False) + "\n")



def clean(conn, apply=False, now=None, age=AGE, record=None):
    """找出并（apply 时）删掉空会话。返回 [(source, session, [路径])]。"""
    now = time.time() if now is None else now
    record = record or (st.HOME / "cleaned.jsonl")
    out = []
    for source, session, file in candidates(conn):
        paths = check(source, file, now, age, session)
        if paths is None:
            continue
        out.append((source, session, [str(p) for p in paths]))
        if apply:
            _remove(paths, source, session, record)
    return out


CACHE = "client-empty-v7.json"   # 每份原件的文件属性、判定；v3（2026-12-03）起不接 mh 的不判空，v4（12-07）记下不接 mh 的，v5（同日）属性带 inode 和纳秒时间、多了 HOLD，v7 重新核对原文回答，旧判定作废。
RULES = "\0rules"                 # 缓存里记下判定时的 unplugged 规则和家目录映射；变了整份作废（名单改了要重判）


def _rules():
    from ..store import instance
    return [list(instance.UNPLUGGED), list(instance.CLIENT_HOMES), str(Path.home())]


def local_verdicts(roots, cache=None):
    """客户端本机（2026-11-27：反过来，在客户端就地判）：roots 下各来源原件的判定 [(source, 判定, 原文件)]，判定见 _verdict，
    空的不列。不看年纪；判法和 check 一样（重新解析原件、不经解析器再看一眼有没有回答），按原件属性缓存在数据目录，dsh 另核同目录所有版本的集合。"""
    cache_file = Path(cache or st.HOME / CACHE)
    try:
        old = json.loads(cache_file.read_text())
    except (OSError, ValueError):
        old = {}
    rules = _rules()
    if not isinstance(old, dict) or old.get(RULES) != rules:      # 坏的、旧规则下的缓存整份重建
        old = {}
    roots = [Path(r) for r in roots]
    new, out = {RULES: rules}, []
    known = marks()

    def cached(source, path):
        if marked(path, known):              # 每轮按现行规则筛会话号，命中的不进原件缓存
            return UNPLUGGED
        key, sig = str(path), _file_stamp(source, path)
        hit = old.get(key)
        verdict = hit[-1] if hit and hit[:-1] == sig else _verdict(source, path, known)
        new[key] = sig + [verdict]
        return verdict

    for source in PUSHED:
        mod = SOURCES.get(source)
        if mod is None or not hasattr(mod, "files"):
            continue
        files = codex.copies() if mod is codex else mod.files()
        if mod is dsh:
            files = dsh.files(include_unknown=True)
        for f in files:
            f = Path(f)
            if any(f.is_relative_to(r) for r in roots):
                verdict = _empty_session(source, f, cached)
                if verdict:
                    out.append((source, verdict, f))
    if new != old:
        try:                                # 缓存写不进去不影响这一轮的判定
            tmp = cache_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(new, ensure_ascii=False))
            os.replace(tmp, cache_file)
        except OSError:
            pass
    return out


def local_empties(roots, cache=None):
    """roots 下的空主会话 [(source, session, 原文件)]；不接 mh 的不算。"""
    return [(s, v, f) for s, v, f in local_verdicts(roots, cache) if v not in NOT_OURS]


HELD = []    # 上一次 excludes 因为认不出归属扣下的原件（推送的日志报数）


def excludes(roots, cache=None):
    """推送时跳过的：空主会话、不接 mh 的会话、配了名单却认不出归属的，连同 target 的那些路径，按 root 分组、相对 root。
    它们从头到尾不到服务机。"""
    roots = [Path(r) for r in roots]
    out = {r: [] for r in roots}
    found = local_verdicts(roots, cache)
    HELD[:] = [f for _, v, f in found if v == HOLD]
    for source, _, f in found:
        for p in target(source, str(f)):
            r = next((r for r in roots if p.is_relative_to(r)), None)
            if r is not None:
                out[r].append(str(p.relative_to(r)))
    return out


def clean_client(roots, apply=False, now=None, age=AGE, record=None, cache=None):
    """客户端清自己的空会话：本机判、本机删，不找服务机（空会话推送时就跳过了，服务机上没有镜像）。
    返回 [(source, session, [路径])]。"""
    now = time.time() if now is None else now
    record = record or (st.HOME / "cleaned.jsonl")
    out = []
    for source, session, f in local_empties(roots, cache):
        if apply:
            paths = check(source, f, now, age, session)
            if paths is None:
                continue
            _remove(paths, source, session, record)
        else:
            paths = target(source, str(f))
            if not _old_enough(paths, now, age):
                continue
        out.append((source, session, [str(p) for p in paths]))
    return out


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="清理空会话（打开了却没开始对话的）：默认只列出，--apply 才删")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--client", action="store_true", help="客户端：本机判、本机删（推送的那些目录）")
    a = ap.parse_args(argv)
    if a.client:
        from ...deploy.migrate import source_roots
        got = clean_client(source_roots(), apply=a.apply)
    else:
        got = clean(st.connect(readonly=not a.apply), apply=a.apply)
    for source, session, paths in got:
        print(f"{'删了' if a.apply else '会删'} {source}:{session}  {'、'.join(paths)}")


if __name__ == "__main__":
    main()
