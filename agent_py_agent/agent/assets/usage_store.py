# LLM: 派生使用账只放在本 owner 既有 data/asset_run_summary.sqlite3 里新增的表中，沿用 RunSummaryIndex 的短连接与原锁，
#   不新建数据库文件、不新增锁；旧版本只认 summary_runs/summary_assets，忽略这里的新表（回滚安全）。
#   正文(heredoc/内联代码)永不落库，只存哈希；同一轮重复抽取先删后写，同一事务提交，不会重复计数。
# 模块用途: 每轮定时执行的执行指纹、资产归属、监控轮次事实与 skill 主动/携带使用的落库及有界维护补抽。
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .usage_fingerprints import SHELL_TOOL_NAMES, classify_shell_call, command_mix_bucket

_LOGGER = logging.getLogger(__name__)
_DB_NAME = "asset_run_summary.sqlite3"
_EXTRACTOR = "usage-fingerprints.v1"
_RUN_ID = re.compile(rb"srun_[0-9a-f]{32}")
_SEALED_NAME = re.compile(r"index\.sealed-\d{8}-(\d{8})-\d{6}\.jsonl")
_SECRET_PATH = re.compile(r"(?i)(secret|credential|password|passwd|token|\.env\b|private[_-]?key|id_rsa|\.pem\b)")
_ACTIVE_SKILL_EVENTS = frozenset({"manual_get", "manual_search", "executed"})
_CARRIED_SKILL_EVENTS = frozenset({"host_injected"})
_ROUND_STATUSES = frozenset({"done", "failed", "cancelled", "unknown"})
_DDL = """
CREATE TABLE IF NOT EXISTS usage_state(key TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS usage_rounds(run_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, rule_id TEXT NOT NULL,
    status TEXT NOT NULL, first_exit INTEGER, started_at REAL NOT NULL, ended_at REAL NOT NULL, seconds REAL NOT NULL,
    tool_calls INTEGER NOT NULL, shell_calls INTEGER NOT NULL, fixed_script INTEGER NOT NULL, adhoc_inline INTEGER NOT NULL,
    template INTEGER NOT NULL, doc_read INTEGER NOT NULL, retries INTEGER NOT NULL, coverage TEXT NOT NULL,
    extracted_at REAL NOT NULL, extractor TEXT NOT NULL, target TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS usage_rounds_job_time ON usage_rounds(job_id, ended_at);
CREATE INDEX IF NOT EXISTS usage_rounds_coverage_time ON usage_rounds(coverage, ended_at);
CREATE TABLE IF NOT EXISTS usage_invocations(run_id TEXT NOT NULL, seq INTEGER NOT NULL, job_id TEXT NOT NULL,
    rule_id TEXT NOT NULL, kind TEXT NOT NULL, fingerprint TEXT NOT NULL, path TEXT NOT NULL,
    content_sha256 TEXT NOT NULL, args TEXT NOT NULL, exit_code INTEGER, started_at REAL NOT NULL,
    ended_at REAL NOT NULL, asset_id TEXT NOT NULL, label TEXT NOT NULL, primary_call INTEGER NOT NULL,
    cwd TEXT NOT NULL DEFAULT '', PRIMARY KEY(run_id, seq));
CREATE INDEX IF NOT EXISTS usage_invocations_job_time ON usage_invocations(job_id, ended_at);
CREATE TABLE IF NOT EXISTS run_asset_usage(run_id TEXT NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL,
    source TEXT NOT NULL, job_id TEXT NOT NULL, rule_id TEXT NOT NULL, count INTEGER NOT NULL,
    failures INTEGER NOT NULL, outcome TEXT NOT NULL, ended_at REAL NOT NULL, label TEXT NOT NULL,
    PRIMARY KEY(run_id, kind, ref, source));
CREATE INDEX IF NOT EXISTS run_asset_usage_ref_time ON run_asset_usage(kind, ref, ended_at);
CREATE INDEX IF NOT EXISTS run_asset_usage_job_time ON run_asset_usage(job_id, ended_at);
CREATE TABLE IF NOT EXISTS usage_skill_events(sequence INTEGER PRIMARY KEY, at REAL NOT NULL, skill_id TEXT NOT NULL,
    event TEXT NOT NULL, task_id TEXT NOT NULL, task_key TEXT NOT NULL, version TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS usage_skill_events_skill_time ON usage_skill_events(skill_id, at);
CREATE INDEX IF NOT EXISTS usage_skill_events_task ON usage_skill_events(task_id);
CREATE TABLE IF NOT EXISTS usage_skill_outcomes(skill_id TEXT NOT NULL, task_key TEXT NOT NULL, outcome TEXT NOT NULL,
    at REAL NOT NULL, PRIMARY KEY(skill_id, task_key));
CREATE INDEX IF NOT EXISTS usage_skill_outcomes_time ON usage_skill_outcomes(skill_id, at);
"""


# LLM: 路径只由可信 owner 根拼出；不创建文件。
# 函数用途: 返回本 owner 使用账所在的既有摘要库路径。
def usage_db_path(owner_home) -> Path:
    return Path(owner_home).absolute() / "data" / _DB_NAME


# LLM: 复用 RunSummaryIndex.connection（既有 index_connection 短连接 + 原 locked_json_path），只补建本模块的表；
#   user_version 不改，旧版本按原条件建自己的表，不会因多出的表报错。
# 函数用途: 打开一个带完整事务的使用账连接（退出时提交，异常回滚）。
@contextmanager
def usage_connection(owner_home):
    from ..workflows.run_summary_index import RunSummaryIndex

    with RunSummaryIndex(owner_home).connection() as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='usage_skill_outcomes_time'").fetchone() is None:
            conn.executescript(_DDL)
        elif not any(row[1] == "cwd" for row in conn.execute("PRAGMA table_info(usage_invocations)")):
            # 早期构建建的调用表没有 cwd 列：补上（旧行为空串，S5 找源文件时退回其它根）。
            conn.execute("ALTER TABLE usage_invocations ADD COLUMN cwd TEXT NOT NULL DEFAULT ''")
        yield conn


# LLM: 只读打开（mode=ro，不取 RunSummaryIndex 的写锁、不建库建表）读一个状态行，供高频刷新在未到期时零写入跳过；
#   库或表不存在、读失败都返回 None，由调用方按"到期"走正式写事务复核。
# 函数用途: 只读取本 owner 使用账的一个状态值。
def _stored_state(owner_home, key):
    import sqlite3
    from contextlib import closing

    from ..io.sqlite_pool import open_budgeted_sqlite

    path = usage_db_path(owner_home)
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
            return None
        with closing(open_budgeted_sqlite(path, path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as conn:
            row = conn.execute("SELECT payload FROM usage_state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None
    except (OSError, ValueError, sqlite3.Error):
        return None


# LLM: 终态记录里只取时间、状态和身份；没有开始时间或被跳过的占位不算一轮。
# 函数用途: 把调度终态记录规整成一轮的基础事实，不可计入时返回 None。
def round_facts(run) -> dict | None:
    if not isinstance(run, dict):
        return None
    run_id, status = str(run.get("run_id") or ""), str(run.get("status") or "")
    # 未经 mark_run_running 的轮次没有 started_at，用领取时间代替；两者都没有说明从未执行。
    started = float(run.get("started_at") or run.get("claimed_at") or 0.0)
    ended = float(run.get("ended_at") or 0.0)
    if not run_id.startswith("srun_") or status not in _ROUND_STATUSES or started <= 0.0 or ended < started:
        return None
    target = run.get("execution_target") if isinstance(run.get("execution_target"), dict) else None
    return {"run_id": run_id, "job_id": str(run.get("job_id") or ""), "rule_id": str(run.get("rule_id") or ""),
            "status": status, "started_at": started, "ended_at": ended, "seconds": round(ended - started, 3),
            "target": ({"kind": str(target.get("kind") or ""), "asset_id": str(target.get("asset_id") or "")}
                       if target else None)}


# LLM: pending 行先给出轮次时长与状态，抽取完成后由同一主键整行覆盖；已抽取过的轮次不会被降回 pending。
# 函数用途: 写入一条待抽取轮次。
def _insert_pending(conn, facts, *, now):
    conn.execute(
        "INSERT OR IGNORE INTO usage_rounds(run_id,job_id,rule_id,status,first_exit,started_at,ended_at,seconds,"
        "tool_calls,shell_calls,fixed_script,adhoc_inline,template,doc_read,retries,coverage,extracted_at,extractor,"
        "target) VALUES(?,?,?,?,NULL,?,?,?,0,0,0,0,0,0,0,'pending',?,?,?)",
        (facts["run_id"], facts["job_id"], facts["rule_id"], facts["status"], facts["started_at"],
         facts["ended_at"], facts["seconds"], now, _EXTRACTOR, _target_text(facts.get("target"))))


# LLM: 执行目标只存"种类:资产ID"短串；空串表示模型执行的轮次。
# 函数用途: 编码/解码轮次行里的执行目标。
def _target_text(target) -> str:
    return f"{target['kind']}:{target['asset_id']}" if target else ""


# LLM: 与 _target_text 对称；缺种类或资产ID都视为模型执行的轮次。
# 函数用途: 把短串还原成执行目标字典。
def _target_from_text(text: str):
    kind, _, asset_id = str(text or "").partition(":")
    return {"kind": kind, "asset_id": asset_id} if kind and asset_id else None


# LLM: ISO 时间带不带时区都按原值解析；非法值返回 0，由调用方回退到轮次结束时间。
# 函数用途: 把索引行的 created_at 转成时间戳。
def _timestamp(value) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


# LLM: 只认结构化身份字段等于本轮 srun 编号的行；退出码只取进程事实里的整数。
# 函数用途: 把一条工具输出索引行规整成一次调用，非本批轮次返回 None。
def _call_from_index_row(row, wanted):
    if not isinstance(row, dict) or str(row.get("kind") or "") not in {"tool_call", "tool_output"}:
        return None
    run_id = next((str(row.get(key) or "") for key in ("task_id", "run_id", "conversation_request_id", "request_id")
                   if str(row.get(key) or "") in wanted), "")
    if not run_id:
        return None
    params = row.get("parameters") if isinstance(row.get("parameters"), dict) else {}
    model = row.get("model_parameters") if isinstance(row.get("model_parameters"), dict) else {}
    process = row.get("tool_process") if isinstance(row.get("tool_process"), dict) else {}
    exit_code = process.get("exit_code", process.get("return_code"))
    command = params.get("command") if isinstance(params.get("command"), str) else model.get("command")
    return run_id, {
        "call_id": str(row.get("scoped_call_id") or row.get("call_id") or ""),
        "tool": str(row.get("tool") or "").rsplit(".", 1)[-1],
        "command": command if isinstance(command, str) else "",
        # run_command 记录的是宿主绑定的 working_dir（registry.effective_cwd，绝对路径）；cwd/workdir 只是少数旧行。
        "cwd": str(params.get("cwd") or params.get("workdir") or params.get("working_dir") or ""),
        "exit_code": exit_code if type(exit_code) is int and -2**31 <= exit_code < 2**31 else None,
        "at": _timestamp(row.get("created_at")),
        # 只留归属要用的几个短字段，不把写文件正文等大参数带进整批内存。
        "parameters": {key: params[key] for key in ("action", "workflow_id", "script_id") if isinstance(params.get(key), str)},
    }


# LLM: 封存段名里带冷行的首末 UTC 日（index.sealed-首日-末日-序号.jsonl）；末日再加两天仍早于本批下限的段不可能含本批的行。
# 函数用途: 判断一个封存段是否整段早于本批轮次。
def _sealed_before(name: str, floor: float) -> bool:
    match = _SEALED_NAME.fullmatch(name)
    if match is None:
        return False
    try:
        last = datetime.strptime(match.group(1), "%Y%m%d").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return False
    return last + 2 * 86400.0 < floor


# LLM: 摘要只覆盖偏移前至多 4 KiB，用来识别"同一 inode 被原地改写"；偏移为 0 时为空串。
# 函数用途: 计算索引文件某偏移之前一小段字节的短摘要。
def _anchor(descriptor: int, offset: int) -> str:
    begin = max(0, offset - 4096)
    return hashlib.sha256(os.pread(descriptor, offset - begin, begin)).hexdigest()[:16] if offset else ""


# LLM: 标记 [时刻 T, 偏移 S, 摘要] 的 S 是 fstat 时最后一个完整行的行末、T 取 fstat 之后的墙钟，所以 T 之后才写入的行都在 S 之后。
#   选"时刻不晚于本批下限"的最近标记，再回退 rewind_bytes 起读：行早于最新标记、尚未抽取的轮次照样找得到。
#   身份 (dev, ino) 变了（压缩换名、轮转）、文件比标记短、或标记前的字节摘要不符（原地改写）时返回 (0, False)：整份重扫并丢弃旧标记。
# 函数用途: 计算一个大索引文件本批的起读偏移，以及旧标记是否仍然有效。
def _scan_start(entry, info, descriptor, floor, *, rewind_bytes) -> tuple[int, bool]:
    if not isinstance(entry, dict) or entry.get("id") != [info.st_dev, info.st_ino]:
        return 0, False
    marks = [mark for mark in entry.get("marks") or () if isinstance(mark, list) and len(mark) == 3]
    if any(mark[1] > info.st_size for mark in marks):
        return 0, False
    usable = [mark for mark in marks if mark[0] <= floor]
    if not usable:
        return 0, True
    _at, offset, digest = max(usable, key=lambda mark: mark[1])
    if _anchor(descriptor, offset) != digest:
        return 0, False
    return max(0, offset - rewind_bytes), True


# LLM: 新标记追加在末尾；相邻两个旧标记至少相隔 spacing_seconds（否则只把最新一个前移），超过 horizon_seconds 的旧标记丢弃，
#   所以每个文件的标记数有界（默认 8 天 / 15 分钟 ≈ 768 个）。
# 函数用途: 返回加入一个新扫描标记后的文件条目。
def _with_mark(entry, info, mark, *, keep, horizon_seconds=8 * 86400.0, spacing_seconds=900.0) -> dict:
    marks = [item for item in (entry.get("marks") or ()) if mark[0] - item[0] <= horizon_seconds] if keep else []
    if len(marks) >= 2 and mark[0] - marks[-2][0] < spacing_seconds:
        marks[-1] = mark
    else:
        marks.append(mark)
    return {"id": [info.st_dev, info.st_ino], "marks": marks}


# LLM: 按块读 [start, EOF)，用 C 层正则只在出现 srun 编号的位置定位所在行，只返回含本批编号的完整行；起点不在行首时先跳过残行，
#   末尾还没写完的半行不读。返回 (行列表, 最后一个完整行的行末)；给了 deadline 且读到一半超时返回 (None, 已读到的行末)。
# 函数用途: 从一个索引文件的指定偏移起找出含本批 srun 编号的行。
def _scan_index_rows(descriptor, start, size, wanted, *, deadline=None, chunk_bytes=4 * 1024 * 1024):
    offset = start
    if start > 0 and os.pread(descriptor, 1, start - 1) != b"\n":
        while offset < size:
            piece = os.pread(descriptor, min(64 * 1024, size - offset), offset)
            newline = piece.find(b"\n")
            offset += len(piece) if newline < 0 else newline + 1
            if newline >= 0 or not piece:
                break
    found, carry, end = [], b"", offset
    while offset < size:
        if deadline is not None and time.monotonic() >= deadline:
            return None, end
        block = os.pread(descriptor, min(chunk_bytes, size - offset), offset)
        if not block:
            break
        offset += len(block)
        data = carry + block if carry else block
        cut = data.rfind(b"\n") + 1
        previous = -1
        # 一行里可能先出现命令文本中的其它 srun 编号，所以检查全部命中而不是第一个。
        for match in _RUN_ID.finditer(data, 0, cut):
            if match.group() not in wanted:
                continue
            line_start = data.rfind(b"\n", 0, match.start()) + 1
            if line_start != previous:
                previous = line_start
                found.append(data[line_start:data.find(b"\n", match.end(), cut)])
        carry, end = data[cut:], end + cut
    return found, end


# LLM: 已锚定在 owner 根下、超过偏移页门槛的索引先用既有持久偏移页按 task_id 精确定位（reader 的 scope 字段含 task_id/run_id），
#   不扫文件；页缺失、落后超过直读尾或候选超额时返回 None（偏移页自己在原后台池里补建），调用方改走标记续读。
# 函数用途: 用既有工具索引偏移页取一批轮次在一个索引文件里的行，不可用时返回 None。
def _page_rows(owner_home, path, run_ids, deadline):
    from ..common.tool_output_paths import TOOL_OUTPUT_INDEX_DEADLINE
    from ..memory_archive.artifact.reader import _verified_scope_index_rows

    token = TOOL_OUTPUT_INDEX_DEADLINE.set(deadline)
    try:
        rows = []
        for run_id in run_ids:
            hits = _verified_scope_index_rows(Path(owner_home), path, run_id)
            if hits is None:
                return None
            rows.extend(hits)
        return rows
    except Exception:  # noqa: BLE001 - 偏移页只是加速路径，任何失败都回落到标记续读。
        _LOGGER.debug("ASSET_USAGE_PAGE_LOOKUP_SKIPPED", exc_info=True)
        return None
    finally:
        TOOL_OUTPUT_INDEX_DEADLINE.reset(token)


# LLM: 修改时间早于本批下限的索引文件与整段更早的封存段直接跳过；不小于 track_bytes 的文件按扫描标记只读新追加的字节，
#   小文件整读。读不到的文件记入 unreadable，不让一个坏文件挡住整批；同一调用在多份索引里出现时按调用身份去重。
#   use_pages 时大文件先查既有偏移页；需要整份扫描的大文件只在调用方显式 allow_full_scan=True 时才读，否则本批全部轮次记入 deferred；
#   deadline 到期时同样不再读并记 deferred。返回 (各轮调用, unreadable, 新扫描标记, deferred)。
# 函数用途: 为一批轮次收集各自的工具调用，大索引只读增量。
def collect_round_calls(owner_home, rounds, marks=None, *, use_pages=False, allow_full_scan=False, deadline=None,
                        margin_seconds=300.0, rewind_bytes=64 * 1024, track_bytes=1024 * 1024):
    from ..common.tool_output_paths import tool_output_index_paths_for_lookup

    wanted = frozenset(item["run_id"] for item in rounds)
    found: dict[str, dict[str, dict]] = {run_id: {} for run_id in wanted}
    unreadable: list[str] = []
    observed: dict[str, dict] = {}
    deferred: set[str] = set()
    if not wanted:
        return {}, unreadable, observed, deferred
    floor = min(item["started_at"] for item in rounds) - margin_seconds
    wanted_bytes = frozenset(run_id.encode() for run_id in wanted)
    anchor = Path(owner_home).expanduser().resolve(strict=False)
    marks = marks if isinstance(marks, dict) else {}
    for path in tool_output_index_paths_for_lookup(Path(owner_home)):
        if _sealed_before(path.name, floor):
            continue
        try:
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            continue
        except OSError as exc:
            unreadable.append(f"{path.name}:{type(exc).__name__}")
            continue
        try:
            info = os.fstat(descriptor)
            seen_at = time.time()
            if not stat.S_ISREG(info.st_mode) or info.st_mtime < floor:
                continue
            key = path.relative_to(anchor).as_posix() if path.is_relative_to(anchor) else str(path)
            tracked = info.st_size >= track_bytes
            if use_pages and tracked and path.is_relative_to(anchor):
                rows = _page_rows(anchor, path, sorted(wanted), deadline)
                if rows is not None:
                    for row in rows:
                        parsed = _call_from_index_row(row, wanted)
                        if parsed is not None:
                            found[parsed[0]].setdefault(parsed[1]["call_id"] or f"anon:{len(found[parsed[0]])}",
                                                        parsed[1])
                    continue
            start, keep = _scan_start(marks.get(key), info, descriptor, floor, rewind_bytes=rewind_bytes) if tracked \
                else (0, False)
            if tracked and start == 0 and not allow_full_scan:
                deferred.update(wanted)
                continue
            lines, end = _scan_index_rows(descriptor, start, info.st_size, wanted_bytes, deadline=deadline)
            if lines is None:
                deferred.update(wanted)
                continue
            if tracked:
                observed[key] = _with_mark(marks.get(key) or {}, info, [seen_at, end, _anchor(descriptor, end)], keep=keep)
            for raw in lines:
                try:
                    parsed = _call_from_index_row(json.loads(raw), wanted)
                except ValueError:
                    continue
                if parsed is not None:
                    run_id, call = parsed
                    found[run_id].setdefault(call["call_id"] or f"anon:{len(found[run_id])}", call)
        except OSError as exc:
            unreadable.append(f"{path.name}:{type(exc).__name__}")
        finally:
            os.close(descriptor)
    return ({run_id: sorted(calls.values(), key=lambda call: call["at"]) for run_id, calls in found.items()},
            unreadable, observed, deferred)


# LLM: 只哈希常规文件且不跟随最后一级链接；超过上限、疑似凭据路径、读不到都返回空串；同一遍维护内缓存。
# 函数用途: 生成带缓存的文件内容 sha256 计算器，供指纹抽取使用。
def file_hasher(*, max_bytes: int = 4 * 1024 * 1024):
    cache: dict[str, str] = {}

    # LLM: 先查缓存；只打开常规文件，读满上限即放弃。
    # 函数用途: 返回单个路径的内容 sha256，失败为空串。
    def digest(path: str) -> str:
        if path in cache:
            return cache[path]
        value = ""
        if path and not _SECRET_PATH.search(path):
            try:
                descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
                try:
                    info = os.fstat(descriptor)
                    if stat.S_ISREG(info.st_mode) and info.st_size <= max_bytes:
                        hasher = hashlib.sha256()
                        while chunk := os.read(descriptor, 1 << 20):
                            hasher.update(chunk)
                        value = hasher.hexdigest()
                finally:
                    os.close(descriptor)
            except OSError:
                value = ""
        cache[path] = value
        return value

    return digest


# LLM: 已登记固定脚本按代码内容 sha256 建表；只用公开 list_scripts 读口（原 Store 锁），读失败按无登记处理。
# 函数用途: 返回本 owner 固定脚本的 {内容sha256: 资产ID}。
def registered_script_hashes(owner_home) -> dict[str, str]:
    try:
        from .script_store import ScriptStore

        store = ScriptStore(Path(owner_home))
        records = store.list_scripts()
    except Exception:  # noqa: BLE001 - 登记表读不到只影响归属，不影响指纹本身。
        _LOGGER.debug("ASSET_USAGE_SCRIPT_REGISTRY_UNAVAILABLE", exc_info=True)
        return {}
    mapping = {}
    for record in records:
        code, asset_id = record.get("code"), record.get("id") or record.get("asset_id")
        if not isinstance(code, str) and isinstance(asset_id, str) and asset_id:
            # list_scripts 只返回元数据投影（不含正文）；正文按 ID 单独读，读不到只影响这一条的归属。
            try:
                code = (store.get_script(asset_id) or {}).get("code")
            except Exception:  # noqa: BLE001 - 单条读失败不影响其它脚本的归属。
                code = None
        if isinstance(code, str) and isinstance(asset_id, str) and asset_id:
            mapping.setdefault(hashlib.sha256(code.encode("utf-8")).hexdigest(), asset_id)
    return mapping


# LLM: 纯计算：调用按时间排序后逐个分类；主记录决定命令构成，脚本指纹重复次数-1 计为同轮重试；
#   第一条带退出码的固定脚本主记录给出 first_exit；workflows/scripts 工具的 run 动作记为对应资产使用。
#   coverage 只在单轮数据异常时由调用方指定为 error。
# 函数用途: 由一轮的基础事实、工具调用和 skill 事件生成要写入的四类行。
def build_round_rows(facts, calls, skill_events, scripts, hash_file, *, now, coverage=None) -> dict:
    invocations, usage, mix = [], {}, {"fixed_script": 0, "adhoc_inline": 0, "template": 0, "doc_read": 0}
    script_seen: dict[str, int] = {}
    first_exit, first_script_seen, shell_calls = None, False, 0
    base = (facts["run_id"], facts["job_id"], facts["rule_id"])

    # LLM: 同一轮内按 (种类, 引用, 来源) 聚合次数与失败数。
    # 函数用途: 累加一条本轮使用计数。
    def add_usage(kind, ref, source, label="", failed=False):
        row = usage.setdefault((kind, ref, source), {"count": 0, "failures": 0, "label": label})
        row["count"] += 1
        row["failures"] += int(failed)

    for call in calls:
        tool = call["tool"]
        params = call["parameters"]
        if tool in {"workflows", "scripts"} and params.get("action") == "run":
            ref = str(params.get("workflow_id" if tool == "workflows" else "script_id") or "")
            if ref:
                add_usage("workflow" if tool == "workflows" else "script", ref, "tool", failed=False)
        if tool not in SHELL_TOOL_NAMES or not call["command"]:
            continue
        shell_calls += 1
        records = classify_shell_call(call["command"], cwd=call["cwd"], workspace_root=call["cwd"], hash_file=hash_file)
        for index, record in enumerate(records):
            asset_id = scripts.get(record["content_sha256"], "") if record["kind"] == "script" and record["content_sha256"] else ""
            failed = call["exit_code"] not in (None, 0)
            if index == 0:
                bucket = command_mix_bucket(record["kind"])
                mix["doc_read" if record["kind"] == "doc_read" else bucket] += 1
                if record["kind"] == "script" and not first_script_seen:
                    first_script_seen, first_exit = True, call["exit_code"]
            if record["kind"] == "script":
                script_seen[record["fingerprint"]] = script_seen.get(record["fingerprint"], 0) + 1
            if asset_id:
                add_usage("script", asset_id, "fingerprint", record["label"], failed)
            add_usage("fingerprint", record["fingerprint"], record["kind"], record["label"], failed)
            invocations.append((base[0], len(invocations), base[1], base[2], record["kind"], record["fingerprint"],
                                record["path"],
                                record["content_sha256"], record["args"], call["exit_code"],
                                call["at"] or facts["ended_at"], facts["ended_at"], asset_id, record["label"],
                                int(index == 0), call["cwd"]))
    for event in skill_events:
        if event["event"] in _ACTIVE_SKILL_EVENTS:
            add_usage("skill", event["skill_id"], "active", event["skill_id"])
        elif event["event"] in _CARRIED_SKILL_EVENTS:
            add_usage("skill", event["skill_id"], "carried", event["skill_id"])
    target = facts.get("target")
    if target and target["kind"] in {"script", "workflow"} and target["asset_id"]:
        add_usage(target["kind"], target["asset_id"], "scheduled_target", failed=facts["status"] != "done")
    outcomes = []
    if facts["status"] in {"done", "failed"}:
        outcome = "helped" if facts["status"] == "done" else "hurt"
        for skill_id in sorted({key[1] for key in usage if key[0] == "skill" and key[2] == "active"}):
            outcomes.append((skill_id, facts["run_id"], outcome, facts["ended_at"]))
    coverage = coverage or ("complete" if calls else ("target" if target else "no_calls"))
    round_row = (facts["run_id"], facts["job_id"], facts["rule_id"], facts["status"], first_exit, facts["started_at"],
                 facts["ended_at"], facts["seconds"], len(calls), shell_calls, mix["fixed_script"], mix["adhoc_inline"],
                 mix["template"], mix["doc_read"], sum(count - 1 for count in script_seen.values()), coverage, now,
                 _EXTRACTOR, _target_text(target))
    usage_rows = [(facts["run_id"], kind, ref, source, facts["job_id"], facts["rule_id"], value["count"],
                   value["failures"], facts["status"], facts["ended_at"], value["label"][:64])
                  for (kind, ref, source), value in usage.items()]
    return {"round": round_row, "invocations": invocations, "usage": usage_rows, "outcomes": outcomes}


# LLM: 同一事务内先删本批轮次的旧派生行再写新行，轮次行整行覆盖；skill 效果按(skill,任务)只记首个结论，重抽不翻转。
# 函数用途: 幂等写入一批已抽取轮次。
def write_round_rows(conn, built_rounds) -> None:
    run_ids = [item["round"][0] for item in built_rounds]
    for start in range(0, len(run_ids), 200):
        chunk = run_ids[start:start + 200]
        marks = ",".join("?" * len(chunk))
        conn.execute(f"DELETE FROM usage_invocations WHERE run_id IN ({marks})", chunk)
        conn.execute(f"DELETE FROM run_asset_usage WHERE run_id IN ({marks})", chunk)
    for item in built_rounds:
        conn.execute("INSERT OR REPLACE INTO usage_rounds VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", item["round"])
        conn.executemany("INSERT INTO usage_invocations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", item["invocations"])
        conn.executemany("INSERT INTO run_asset_usage VALUES(?,?,?,?,?,?,?,?,?,?,?)", item["usage"])
        conn.executemany("INSERT OR IGNORE INTO usage_skill_outcomes VALUES(?,?,?,?)", item["outcomes"])


# LLM: 读一批轮次在本 owner skill 使用镜像里的事件（task_id 等于 srun 编号）；镜像缺失时返回空。
# 函数用途: 取一批轮次的 skill 使用事件。
def _round_skill_events(conn, run_ids) -> dict[str, list[dict]]:
    events: dict[str, list[dict]] = {run_id: [] for run_id in run_ids}
    for start in range(0, len(run_ids), 200):
        chunk = run_ids[start:start + 200]
        rows = conn.execute(f"SELECT task_id,skill_id,event FROM usage_skill_events WHERE task_id IN "
                            f"({','.join('?' * len(chunk))}) ORDER BY sequence", chunk).fetchall()
        for task_id, skill_id, event in rows:
            events[task_id].append({"skill_id": skill_id, "event": event})
    return events


# LLM: 抽取在连接外完成（扫描索引、哈希文件），只有读标记与最后的写入进入短事务；skill 事件读与写同属一次连接。
#   扫描标记与轮次行同一事务提交（标记只是加速提示，并发写者后写覆盖也只会多读一些字节）；deferred 的轮次不写抽取结果，
#   只保留/补登 pending，留给维护拍。use_pages / allow_full_scan / deadline 原样交给 collect_round_calls。
# 函数用途: 抽取并写入一批轮次，返回本批统计。
def extract_rounds(owner_home, rounds, *, now=None, use_pages=False, allow_full_scan=False, deadline=None) -> dict:
    current = time.time() if now is None else float(now)
    rounds = [item for item in rounds if item is not None]
    if not rounds:
        return {"rounds": 0, "calls": 0, "unreadable": [], "deferred": []}
    with usage_connection(owner_home) as conn:
        marks = _state(conn, "index_marks", {})
    calls, unreadable, observed, deferred = collect_round_calls(owner_home, rounds, marks, use_pages=use_pages,
                                                                allow_full_scan=allow_full_scan, deadline=deadline)
    scripts = registered_script_hashes(owner_home)
    hash_file = file_hasher()
    with usage_connection(owner_home) as conn:
        skill_events = _round_skill_events(conn, [item["run_id"] for item in rounds])
        built = []
        for item in rounds:
            if item["run_id"] in deferred:
                _insert_pending(conn, item, now=current)
                continue
            try:
                built.append(build_round_rows(item, calls.get(item["run_id"], []), skill_events[item["run_id"]],
                                              scripts, hash_file, now=current))
            except Exception:  # noqa: BLE001 - 单轮异常数据记为 error 后继续，不能让一轮卡住整个 owner 的补抽。
                _LOGGER.debug("ASSET_USAGE_ROUND_UNPARSEABLE", exc_info=True)
                built.append(build_round_rows(item, [], [], {}, hash_file, now=current, coverage="error"))
        write_round_rows(conn, built)
        if observed:
            # 超过 8 天没有新标记的条目（文件已删除或换代）随这次写入一并丢弃，状态行大小有界。
            fresh = time.time() - 8 * 86400.0
            merged = {**_state(conn, "index_marks", {}), **observed}
            _save_state(conn, "index_marks", {key: value for key, value in merged.items()
                                              if isinstance(value, dict) and value.get("marks")
                                              and value["marks"][-1][0] >= fresh})
    return {"rounds": len(built), "calls": sum(len(calls.get(item["round"][0], ())) for item in built),
            "unreadable": unreadable[:8], "deferred": sorted(deferred)}


# LLM: 状态行是 JSON；坏值按缺省处理，不抛错。
# 函数用途: 读取一个维护续点。
def _state(conn, key, default):
    row = conn.execute("SELECT payload FROM usage_state WHERE key=?", (key,)).fetchone()
    try:
        value = json.loads(row[0]) if row else default
    except (TypeError, ValueError):
        value = default
    return value if isinstance(value, type(default)) else default


# LLM: 只在调用方已开启的写事务里执行；同键覆盖，不新增任何锁。
# 函数用途: 保存一个维护续点。
def _save_state(conn, key, value) -> None:
    conn.execute("INSERT INTO usage_state(key,payload) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET payload=excluded.payload",
                 (key, json.dumps(value, sort_keys=True)))


# LLM: owner 解析口径与 owner_maintenance.advance_scheduler_history_slice 相同；只读投影，不建库、不回填。
# 函数用途: 返回本 owner 调度历史投影的只读读口与终态行解析器。
def _history_index(home):
    from ..scheduler.history_index import SchedulerHistoryIndex
    from ..scheduler.repository import _SchedulerRecordParsing

    parser = _SchedulerRecordParsing()
    parser.owner = {"provider": home.owner_provider or "local", "kind": home.owner_kind or "main",
                    "id": home.owner_id or "local/main"}
    return (SchedulerHistoryIndex(Path(home.owner_scheduler_history_jsonl), parser.owner, parser._parse_run,
                                  read_only=True), parser._parse_run)


# LLM: 用调度历史投影的公开 read(since, until) 取 [start, start+span] 内的终态；超过一页就折半窗口，绝不跳过未处理的行；
#   索引未完整时返回 None（保留续点，下拍再试）。owner 解析口径与 owner_maintenance.advance_scheduler_history_slice 相同。
# 函数用途: 从调度历史取下一页终态轮次，返回 (行, 窗口终点, 实际窗口秒数)。
def history_window(home, start, *, now, limit, span):
    index, _parse = _history_index(home)
    span = max(1.0, min(span, now - start))
    for _attempt in range(24):
        until = min(now, start + span)
        rows, errors = index.read(since=start, until=until, limit=limit)
        if "SCHEDULER_HISTORY_READ_FAILED" in errors or (not rows and "SCHEDULER_HISTORY_INDEX_INCOMPLETE" in errors):
            return None
        if len(rows) <= limit:
            return rows, until, span
        span = max(1.0, span / 2)
    return None


# LLM: 镜像只按原账本序号前进；序号出现缺口（原账本已裁掉）记 gap 而不补造；每拍最多一页。
# 函数用途: 把本 owner skill 使用账本的新事件镜像进使用账，供窗口统计与轮次归属。
def mirror_skill_events(owner_home, conn, *, limit=2000) -> dict:
    from ..capability.skill_usage_ledger import _canonical_skill_id, _ledger_rows, _usage_store

    try:
        rows = _ledger_rows(_usage_store(Path(owner_home)))
    except Exception:  # noqa: BLE001 - 账本不可读时保留水位，下拍再试。
        return {"copied": 0, "error": "skill_ledger_unreadable"}
    state = _state(conn, "skill_mirror", {"sequence": 0, "gaps": 0})
    fresh = [row for row in rows if type(row.get("sequence")) is int and row["sequence"] > state["sequence"]][:limit]
    if fresh and state["sequence"] and fresh[0]["sequence"] != state["sequence"] + 1:
        state["gaps"] += 1
    values = []
    for row in fresh:
        values.append((row["sequence"], _timestamp(row.get("at")),
                       _canonical_skill_id(str(row.get("kind") or "skill"), str(row.get("skill_id") or "")),
                       str(row.get("event") or ""), str(row.get("task_id") or ""),
                       str(row.get("task_key") or row.get("task_id") or row.get("request_id") or ""),
                       str(row.get("version_ref") or row.get("content_sha256") or "")[:64]))
    conn.executemany("INSERT OR IGNORE INTO usage_skill_events VALUES(?,?,?,?,?,?,?)", values)
    if fresh:
        state["sequence"] = fresh[-1]["sequence"]
    _save_state(conn, "skill_mirror", state)
    return {"copied": len(values), "gaps": state["gaps"]}


# LLM: 执行器/引擎原有计数不变；这里按 summary_runs 的 rowid 水位把每条运行复制成 run_asset_usage 行，
#   使脚本/工作流的全部次数从同一张表查询；没有 run_at 的旧迁移凭据只推进水位。
# 函数用途: 把执行器与引擎的运行记录镜像为使用行。
def mirror_runner_runs(conn, *, limit=512) -> dict:
    state = _state(conn, "runner_mirror", {"rowid": 0})
    rows = conn.execute("SELECT rowid,kind,asset_id,run_id,run_at,failed,payload FROM summary_runs WHERE rowid>? "
                        "ORDER BY rowid LIMIT ?", (state["rowid"], limit)).fetchall()
    values = []
    for rowid, kind, asset_id, run_id, run_at, failed, payload in rows:
        state["rowid"] = rowid
        if run_at is None or kind not in {"script", "workflow"}:
            continue
        try:
            status = str(json.loads(payload or "{}").get("status") or "")
        except ValueError:
            status = ""
        values.append((f"summary:{run_id}", kind, asset_id, "runner" if kind == "script" else "engine", "", "", 1,
                       int(bool(failed)), status, _timestamp(run_at), ""))
    conn.executemany("INSERT OR IGNORE INTO run_asset_usage VALUES(?,?,?,?,?,?,?,?,?,?,?)", values)
    _save_state(conn, "runner_mirror", state)
    return {"copied": len(values)}


# LLM: 明细（单轮调用序列与逐指纹使用行）保留 invocation_days，按 (结束时间, run_id) 续点逐轮用主键删除；
#   轮次、资产使用行与 skill 事件/效果保留 aggregate_days，删轮次时一并删掉它残留的全部明细。
#   只扫小表 usage_rounds 定位轮次，大表全走 run_id 主键前缀；每拍每类最多 limit 轮/行。
# 函数用途: 有界清理过期使用账。
def prune_usage(conn, *, now, invocation_days=31, aggregate_days=92, limit=2000) -> int:
    detail_cut, aggregate_cut = now - invocation_days * 86400.0, now - aggregate_days * 86400.0
    state = _state(conn, "prune", {"ended_at": 0.0, "run_id": ""})
    removed = 0
    detail = conn.execute(
        "SELECT run_id,ended_at FROM usage_rounds WHERE (ended_at>? OR (ended_at=? AND run_id>?)) AND ended_at<? "
        "ORDER BY ended_at,run_id LIMIT ?",
        (state["ended_at"], state["ended_at"], state["run_id"], detail_cut, limit)).fetchall()
    for run_id, _ended in detail:
        removed += conn.execute("DELETE FROM usage_invocations WHERE run_id=?", (run_id,)).rowcount
        removed += conn.execute("DELETE FROM run_asset_usage WHERE run_id=? AND kind='fingerprint'", (run_id,)).rowcount
    if detail:
        state = {"ended_at": detail[-1][1], "run_id": detail[-1][0]}
        _save_state(conn, "prune", state)
    for (run_id,) in conn.execute("SELECT run_id FROM usage_rounds WHERE ended_at<? LIMIT ?",
                                  (aggregate_cut, limit)).fetchall():
        for table in ("usage_invocations", "run_asset_usage", "usage_rounds"):
            removed += conn.execute(f"DELETE FROM {table} WHERE run_id=?", (run_id,)).rowcount
    # 执行器/引擎镜像行没有轮次行：按 run_id 前缀范围走主键索引。
    removed += conn.execute(
        "DELETE FROM run_asset_usage WHERE rowid IN (SELECT rowid FROM run_asset_usage WHERE run_id>='summary:' "
        "AND run_id<'summary;' AND ended_at<? LIMIT ?)", (aggregate_cut, limit)).rowcount
    for table in ("usage_skill_events", "usage_skill_outcomes"):
        removed += conn.execute(f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} WHERE at<? LIMIT ?)",
                                (aggregate_cut, limit)).rowcount
    return removed


# LLM: 每个 owner（local/main 与飞书 scoped owner 同一入口）的维护片：没有调度历史也没有使用账时什么都不建；
#   否则依次镜像 skill 事件与执行器运行、按调度历史补登记、抽取 pending 轮次（每批至多 max_rounds 轮且只扫一遍工具索引，批与批之间检查时限），
#   最后有界清理。返回值很小，会并入 maintenance.json。
# 函数用途: 为一个 owner 推进一片使用账维护。
def run_owner_usage_maintenance(home, *, now=None, max_rounds=512, max_seconds=5.0, backfill_days=7,
                                history_page=512, history_margin_seconds=600.0) -> dict:
    current = time.time() if now is None else float(now)
    owner_home = Path(home.owner_home_dir)
    history = Path(home.owner_scheduler_history_jsonl)
    if not history.is_file() and not usage_db_path(owner_home).is_file():
        return {"executed": False, "reason": "no_scheduler_history"}
    deadline = time.monotonic() + max_seconds
    result = {"executed": True, "rounds": 0, "calls": 0, "partial": False}
    with usage_connection(owner_home) as conn:
        result["skills"] = mirror_skill_events(owner_home, conn)
        result["runner"] = mirror_runner_runs(conn)
        cursor = _state(conn, "history_cursor", {"ended_at": current - backfill_days * 86400.0})["ended_at"]
    # 本拍内从续点逐页读到当前时刻（页满就折半、页稀就倍增窗口），批与批之间检查时限；读不完留到下拍。
    start, span, reached = cursor, current - cursor, not history.is_file()
    while not reached and time.monotonic() < deadline:
        window = history_window(home, start, now=current, limit=history_page, span=span)
        if window is None:
            result["history"] = "pending"
            break
        rows, until, used = window
        with usage_connection(owner_home) as conn:
            for facts in filter(None, map(round_facts, rows)):
                _insert_pending(conn, facts, now=current)
            # 终态行可能晚于结束时间才进入历史投影：保存的续点回退一个余量，下拍重读，已登记轮次由 INSERT OR IGNORE 跳过。
            _save_state(conn, "history_cursor", {"ended_at": max(cursor, until - history_margin_seconds)})
        start, span, reached = until, used * 2, until >= current
    result["partial"] = not reached
    while time.monotonic() < deadline:
        with usage_connection(owner_home) as conn:
            pending = conn.execute("SELECT run_id,job_id,rule_id,status,started_at,ended_at,seconds,target FROM usage_rounds "
                                   "WHERE coverage='pending' ORDER BY ended_at LIMIT ?", (max_rounds,)).fetchall()
        if not pending:
            break
        batch = [{"run_id": row[0], "job_id": row[1], "rule_id": row[2], "status": row[3], "started_at": row[4],
                  "ended_at": row[5], "seconds": row[6], "target": _target_from_text(row[7])} for row in pending]
        stats = extract_rounds(owner_home, batch, now=current, allow_full_scan=True)
        result["rounds"] += stats["rounds"]
        result["calls"] += stats["calls"]
        if stats["unreadable"]:
            result["unreadable"] = stats["unreadable"]
        if len(pending) < max_rounds:
            break
    else:
        result["partial"] = True
    with usage_connection(owner_home) as conn:
        result["pruned"] = prune_usage(conn, now=current)
        if conn.execute("SELECT 1 FROM usage_rounds WHERE coverage='pending' LIMIT 1").fetchone():
            result["partial"] = True
    return result


# LLM: owner 维护入口的隔离包装：任何异常只返回结构化错误码，不影响原留存维护的其它效果与状态写入。
# 函数用途: 在原 owner 维护拍里安全地推进使用账维护。
def run_owner_usage_maintenance_isolated(home, *, now=None) -> dict:
    try:
        return run_owner_usage_maintenance(home, now=now)
    except Exception as exc:  # noqa: BLE001 - 派生使用账故障不能拖垮 owner 留存维护。
        _LOGGER.warning("ASSET_USAGE_MAINTENANCE_FAILED error_type=%s", type(exc).__name__)
        return {"executed": False, "reason": "asset_usage_unavailable", "error_type": type(exc).__name__}


# LLM: 高频刷新的到期戳放在本 owner 使用账自己的状态表（usage_state 的 refresh 行），不放 maintenance.json：那里每次写都要在
#   维护锁内核对并抬 maintenance_epoch，会让进行中的留存回执失效、留存立即到期。先只读查戳，未到期零写入；到期时在同一个
#   写事务里复核并先写戳（RunSummaryIndex 原锁下的 CAS 认领，跨进程也只有一个刷新者），再跑与每日维护同一个有界维护片
#   （同一 5 s 预算）。戳先于维护写入，失败也等下一个间隔，不会每拍重试拖慢维护线程。interval<=0 表示只靠每日留存维护。
# 函数用途: 间隔到期时为一个 owner 刷新使用账；未到期、关闭、没有调度历史或出错时返回结构化结果，不抛异常。
def refresh_owner_usage_if_due(home, *, interval_seconds, now=None, max_seconds=5.0) -> dict:
    current = time.time() if now is None else float(now)
    if type(interval_seconds) not in (int, float) or not interval_seconds > 0:
        return {"executed": False, "reason": "disabled"}
    try:
        owner_home = Path(home.owner_home_dir)
        if not Path(home.owner_scheduler_history_jsonl).is_file():
            return {"executed": False, "reason": "no_scheduler_history"}
        stamp = _stored_state(owner_home, "refresh")
        last = stamp.get("at") if isinstance(stamp, dict) else None
        if type(last) is float and 0 <= current - last < interval_seconds:
            return {"executed": False, "reason": "not_due"}
        with usage_connection(owner_home) as conn:
            last = _state(conn, "refresh", {}).get("at")
            if type(last) is float and 0 <= current - last < interval_seconds:
                return {"executed": False, "reason": "not_due"}
            _save_state(conn, "refresh", {"at": current})
        return run_owner_usage_maintenance(home, now=current, max_seconds=max_seconds)
    except Exception as exc:  # noqa: BLE001 - 派生使用账故障不能拖垮所在的维护拍。
        _LOGGER.warning("ASSET_USAGE_REFRESH_FAILED error_type=%s", type(exc).__name__)
        return {"executed": False, "reason": "asset_usage_unavailable", "error_type": type(exc).__name__}


# LLM: 接受 MyAgentHomePaths 或 owner 根目录路径（<根>/owners/<owner 编号>）；路径按规范 owner 编号纯解析，不建目录。
# 函数用途: 把调用方给的 owner 根统一成带调度路径与 owner 身份的 home 对象。
def _owner_home_paths(owner_home):
    if hasattr(owner_home, "owner_home_dir"):
        return owner_home
    from ..common.home_paths import home_paths
    from ..user_space.owner_resolver import (
        home_paths_with_owner,
        owner_identity_from_owner_id,
        resolve_owner_home,
    )

    parts = Path(owner_home).absolute().parts
    position = len(parts) - 1 - parts[::-1].index("owners")
    root = Path(*parts[:position])
    identity = owner_identity_from_owner_id("/".join(parts[position + 1:]))
    return home_paths_with_owner(home_paths(root), resolve_owner_home(root, identity))


# LLM: 终态只认调度历史投影的精确查询；投影未完整或读失败时无法证明，返回 (None, False)。
# 函数用途: 查一个 run 的终态记录，返回 (终态或 None, 查询是否权威)。
def _terminal_run(home, run_id):
    if not Path(home.owner_scheduler_history_jsonl).is_file():
        return None, True
    index, parse = _history_index(home)
    rows, errors = index.read(run_id=run_id)
    if rows:
        run, error = parse(rows[0], terminal=True)
        return (run if not error else None), True
    return None, not {"SCHEDULER_HISTORY_INDEX_INCOMPLETE", "SCHEDULER_HISTORY_READ_FAILED"} & set(errors)


# LLM: 只读入口（initialize_storage=False）不建目录与投影，只读账本快照里的非终态运行。
# 函数用途: 判断一个 run 是否仍在执行或排队。
def _run_active(home, run_id) -> bool:
    from ..scheduler.repository import SchedulerRepository

    if not Path(home.owner_scheduler_store_json).is_file():
        return False
    repository = SchedulerRepository(home.owner_scheduler_dir, owner_provider=home.owner_provider,
                                     owner_kind=home.owner_kind, owner_id=home.owner_id, initialize_storage=False)
    return repository.get_active_run(run_id, include_clock=False) is not None


# LLM: 给 Wave 2 影子运行在生产轮次结束后、任何调度锁之外调用：只处理给定的 srun 编号；已抽取（非 pending）的直接返回已有
#   覆盖度（幂等，不重写）；其余按调度历史投影精确查终态，查到才用与维护相同的写路径抽取。工具行先查既有偏移页（按 task_id
#   定位，不扫文件），页不可用时只按扫描标记读该轮开始以后追加的字节；需要整份扫描（还没有可用标记）或超出 budget_seconds
#   时不读，记 pending 留给维护拍。读写故障同样只让这些轮次返回 pending（记告警），不向生产收尾路径抛异常。
#   返回 {run_id: complete|target|no_calls|error|pending|not_finished|not_found}。
# 函数用途: 按需立即抽取指定的已结束轮次，返回每个 run 的覆盖度。
def extract_rounds_now(owner_home, run_ids, *, budget_seconds=2.0) -> dict:
    deadline = time.monotonic() + max(0.0, float(budget_seconds))
    home = _owner_home_paths(owner_home)
    wanted = list(dict.fromkeys(str(item or "") for item in run_ids))
    result = {run_id: "not_found" for run_id in wanted if not _RUN_ID.fullmatch(run_id.encode())}
    candidates = [run_id for run_id in wanted if run_id not in result]
    try:
        _extract_now(home, candidates, result, deadline)
    except Exception as exc:  # noqa: BLE001 - 按需抽取只是提速，失败的轮次照常由维护拍补抽。
        _LOGGER.warning("ASSET_USAGE_EXTRACT_NOW_FAILED error_type=%s", type(exc).__name__)
        result.update({run_id: "pending" for run_id in candidates if run_id not in result})
    return result


# LLM: extract_rounds_now 的主体：先批量读已有覆盖度，再逐个确认终态/活动状态，最后一次抽取并读回覆盖度。
# 函数用途: 把候选 run 的覆盖度写进 result。
def _extract_now(home, candidates, result, deadline) -> None:
    if not candidates:
        return
    owner_dir = Path(home.owner_home_dir)
    marks = ",".join("?" * len(candidates))
    with usage_connection(owner_dir) as conn:
        known = dict(conn.execute(f"SELECT run_id,coverage FROM usage_rounds WHERE run_id IN ({marks})",
                                  candidates).fetchall())
    rounds = []
    for run_id in candidates:
        if known.get(run_id, "pending") != "pending":
            result[run_id] = known[run_id]
            continue
        terminal, authoritative = _terminal_run(home, run_id)
        facts = round_facts(terminal)
        if facts is not None:
            rounds.append(facts)
        elif terminal is None and _run_active(home, run_id):
            result[run_id] = "not_finished"
        else:
            # 终态存在但从未执行（没有开始时刻）也不是一轮；投影未完整时无法证明，先报 pending。
            result[run_id] = "not_found" if authoritative else "pending"
    if not rounds:
        return
    if time.monotonic() < deadline:
        extract_rounds(owner_dir, rounds, use_pages=True, allow_full_scan=False, deadline=deadline)
    else:
        with usage_connection(owner_dir) as conn:
            for facts in rounds:
                _insert_pending(conn, facts, now=time.time())
    marks = ",".join("?" * len(rounds))
    with usage_connection(owner_dir) as conn:
        result.update(conn.execute(f"SELECT run_id,coverage FROM usage_rounds WHERE run_id IN ({marks})",
                                   [facts["run_id"] for facts in rounds]).fetchall())
