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
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from itertools import islice
from pathlib import Path

from ..common.cache_freshness import cache_stat_signature
from ..common.home_paths import owner_run_storage_key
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
CREATE TABLE IF NOT EXISTS usage_source_checks(run_id TEXT PRIMARY KEY, revision TEXT,
    seen INTEGER NOT NULL, checked_at REAL NOT NULL, payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS usage_source_revision ON usage_source_checks(revision, checked_at);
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
CREATE INDEX IF NOT EXISTS usage_rounds_expiry ON usage_rounds(ended_at, run_id);
CREATE INDEX IF NOT EXISTS usage_skill_events_expiry ON usage_skill_events(at);
CREATE INDEX IF NOT EXISTS usage_skill_outcomes_expiry ON usage_skill_outcomes(at);
CREATE INDEX IF NOT EXISTS run_asset_summary_expiry ON run_asset_usage(ended_at)
    WHERE run_id>='summary:' AND run_id<'summary;';
"""


# LLM: 路径只由可信 owner 根拼出；不创建文件。
# 函数用途: 返回本 owner 使用账所在的既有摘要库路径。
def usage_db_path(owner_home) -> Path:
    return Path(owner_home).absolute() / "data" / _DB_NAME


@contextmanager
def readonly_usage_connection(owner_home, table='usage_skill_outcomes'):
    """只读打开使用账，缺库或缺表时返回 None。table=None 只检查库。"""
    import sqlite3
    from contextlib import closing

    from ..io.sqlite_pool import open_budgeted_sqlite

    path = usage_db_path(owner_home)
    try:
        info = path.lstat()
    except FileNotFoundError:
        yield None
        return
    if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
        yield None
        return
    with closing(open_budgeted_sqlite(path, path.as_uri() + '?mode=ro', uri=True, timeout=1)) as conn:
        try:
            ready = table is None or conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        except sqlite3.Error:
            ready = None
        yield conn if ready else None


# LLM: 复用 RunSummaryIndex.connection（既有 index_connection 短连接 + 原 locked_json_path），只补建本模块的表；
#   user_version 不改，旧版本按原条件建自己的表，不会因多出的表报错。
# 函数用途: 打开一个带完整事务的使用账连接（退出时提交，异常回滚）。
@contextmanager
def usage_connection(owner_home):
    from ..workflows.run_summary_index import RunSummaryIndex

    with RunSummaryIndex(owner_home).connection() as conn:
        # 老库或建索引中断后只补缺项；补列与补索引可在同一次打开完成。
        if conn.execute("SELECT count(*) FROM sqlite_master WHERE type='index' AND name IN ("
                        "'usage_rounds_expiry','usage_skill_events_expiry','usage_skill_outcomes_expiry',"
                        "'run_asset_summary_expiry','usage_skill_outcomes_time','usage_source_revision')").fetchone()[0] != 6:
            conn.executescript(_DDL)
        if not any(row[1] == "cwd" for row in conn.execute("PRAGMA table_info(usage_invocations)")):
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
    # 直跑工具、固定目标和安静结束的先跑脚本都由调度宿主收口。修复转入模型时仍须等工作区定位。
    observation = run.get("pre_script_observation")
    host_only = (not run.get("started_at") or run.get("use_llm") is False or target is not None
                 or run.get("delivery_reason") in ("pre_script_quiet", "tool_only_internal_result", "tool_rule_result")
                 or isinstance(observation, dict) and observation.get("status") == "quiet")
    return {"run_id": run_id, "job_id": str(run.get("job_id") or ""), "rule_id": str(run.get("rule_id") or ""),
            "status": status, "started_at": started, "ended_at": ended, "seconds": round(ended - started, 3),
            "host_only": host_only and run.get("model_call_count", 0) == 0,
            "target": ({"kind": str(target.get("kind") or ""), "asset_id": str(target.get("asset_id") or "")}
                       if target else None)}


# LLM: pending 行先给出轮次时长与状态，抽取完成后由同一主键整行覆盖；已抽取过的轮次不会被降回 pending。
# 函数用途: 写入一条待抽取轮次。
def _insert_pending(conn, facts, *, now):
    added = conn.execute(
        "INSERT OR IGNORE INTO usage_rounds(run_id,job_id,rule_id,status,first_exit,started_at,ended_at,seconds,"
        "tool_calls,shell_calls,fixed_script,adhoc_inline,template,doc_read,retries,coverage,extracted_at,extractor,"
        "target) VALUES(?,?,?,?,NULL,?,?,?,0,0,0,0,0,0,0,'pending',?,?,?)",
        (facts["run_id"], facts["job_id"], facts["rule_id"], facts["status"], facts["started_at"],
         facts["ended_at"], facts["seconds"], now, _EXTRACTOR, _target_text(facts.get("target"))))
    if added.rowcount and facts.get("host_only"):
        _save_state(conn, "lookup_retry:" + facts["run_id"], {"host_only": True})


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


def _index_run_id(row, wanted):
    if not isinstance(row, dict) or str(row.get("kind") or "") not in {"tool_call", "tool_output"}:
        return ""
    return next((str(row.get(key) or "") for key in ("task_id", "run_id", "conversation_request_id", "request_id")
                 if str(row.get(key) or "") in wanted), "")


# LLM: 只认结构化身份字段等于本轮 srun 编号的行；退出码只取进程事实里的整数。
# 函数用途: 把一条工具输出索引行规整成一次调用，非本批轮次返回 None。
def _call_from_index_row(row, wanted):
    run_id = _index_run_id(row, wanted)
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


# 函数用途: 在计算整批时间下限前逐行转换，不能让坏时间混入比较或日期运算。
def _round_days(rounds, errors):
    days = {}
    for item in rounds:
        run_id = item["run_id"]
        field = "started_at"
        try:
            start = item[field]
            first = date.fromtimestamp(start) - timedelta(days=1)
            field = "ended_at"
            # 单独查调用的读者允许只给起始时刻，待办表始终同时提供两个值。
            end = item.get(field, start)
            if end <= 0:
                raise ValueError("轮次结束时间必须大于零")
            last = date.fromtimestamp(end) + timedelta(days=1)
            if end < start:
                raise ValueError("轮次结束时间早于开始时间")
        except (OSError, ValueError, OverflowError, TypeError) as exc:
            errors[run_id] = {"reason": f"invalid_{field}", "error_type": type(exc).__name__}
            continue
        days[run_id] = first, last
    return days


def _round_folders(owner_home, run_id, dates):
    first, last = dates
    key = owner_run_storage_key(run_id)
    for offset in range((last - first).days + 1):
        yield owner_home / "runs" / (first + timedelta(days=offset)).isoformat() / key


# 函数用途: 一批只读一次公共来源，优先取实际绑定的工作区，未定位的再按轮次日期找。
def _round_index_paths(owner_home: Path, days, bound) -> tuple[Path, ...]:
    from ..common.tool_output_paths import (
        check_tool_output_index_deadline,
        task_tool_output_index,
        tool_output_index_paths_for_lookup,
    )

    check_tool_output_index_deadline()
    own = []
    for run_id, dates in days.items():
        if run_id in bound:
            own.append(bound[run_id])
            continue
        for folder in _round_folders(owner_home, run_id, dates):
            if (index := task_tool_output_index(owner_home, folder)) is not None:
                own.append(index)
    return (*tool_output_index_paths_for_lookup(owner_home, include_history=False), *dict.fromkeys(own))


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


# 函数用途: 同一行可能有多个轮次编号，只交付含目标编号的完整行一次。
def _matching_lines(data, cut, wanted):
    previous = -1
    for match in _RUN_ID.finditer(data, 0, cut):
        if wanted is not None and match.group() not in wanted:
            continue
        line_start = data.rfind(b"\n", 0, match.start()) + 1
        if line_start != previous:
            previous = line_start
            yield data[line_start:data.find(b"\n", match.end(), cut)]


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
        found.extend(_matching_lines(data, cut, wanted))
        carry, end = data[cut:], end + cut
        # 只找本次追加触及的轮次时，沿用扫描块大小，每拍交付一片完整行。
        if wanted is None and end > start:
            break
    return found, end


def _shared_stamp(owner_home):
    from ..common.tool_output_paths import tool_output_root

    try:
        return list(cache_stat_signature((tool_output_root(owner_home) / "index.jsonl").lstat()))
    # absent: 还没有公共索引，或者旧文件已封存，新文件尚未发布。
    except FileNotFoundError:
        return None


def _shared_changes(owner_home, cursor):
    """普通追加只唤醒尾部真正提到的轮次。换代、截短或锚点变化时从新文件开头分片核对。"""
    from ..common.nofollow_fs import open_readonly_file_beneath

    stamp = _shared_stamp(owner_home)
    if not cursor.get("more") and cursor.get("stamp") == stamp:
        return cursor, set()
    if stamp is None:
        return {}, set()
    descriptor = open_readonly_file_beneath(owner_home, ("blobs", "tool_outputs", "index.jsonl"))
    try:
        info = os.fstat(descriptor)
        stamp = list(cache_stat_signature(info))
        previous = cursor.get("stamp")
        start = 0
        if previous and previous[:2] == stamp[:2] and (previous == stamp or previous[2] < info.st_size):
            end = cursor["end"]
            if end <= info.st_size and _anchor(descriptor, end) == cursor["anchor"]:
                start = end
        lines, end = _scan_index_rows(descriptor, start, info.st_size, None)
        updated = {"stamp": stamp, "end": end, "anchor": _anchor(descriptor, end),
                   "more": start < end < info.st_size}
    finally:
        os.close(descriptor)
    touched = set()
    for raw in lines:
        try:
            row = json.loads(raw)
        # absent: 坏行与正常抽取一样，不提供可归属的调用。
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict) and row.get("kind") in ("tool_call", "tool_output"):
            for key in ("task_id", "run_id", "conversation_request_id", "request_id"):
                value = row.get(key)
                if isinstance(value, str) and value.startswith("srun_"):
                    touched.add(value)
    return updated, touched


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


# 函数用途: 有编号以编号为准，旧索引缺编号时按同一结构化记录在本来源的出现次序对齐。
def _observation_key(call):
    return call["call_id"], call.get("anonymous")


# LLM: 修改时间早于本批下限的索引文件与整段更早的封存段直接跳过；不小于 track_bytes 的文件按扫描标记只读新追加的字节，
#   小文件整读。读不到的文件记入 unreadable，不让一个坏文件挡住整批；同一调用在多份索引里出现时按调用身份去重。
#   需要整份扫描的大文件只在调用方显式 allow_full_scan=True 时才读，否则只延期用到该来源的轮次；
#   deadline 到期时同样不再读并记 deferred。返回 (各轮调用, unreadable, 新扫描标记, deferred)。
# 函数用途: 为一批轮次收集各自的工具调用，大索引只读增量。
def collect_round_calls(owner_home, rounds, marks=None, *, allow_full_scan=False, deadline=None,
                        margin_seconds=300.0, rewind_bytes=64 * 1024, track_bytes=1024 * 1024, timed_out=None,
                        date_errors=None, unlocated=None, shared_cursor=None):
    from ..common.nofollow_fs import open_readonly_file_beneath
    from ..common.tool_output_paths import (
        ToolOutputIndexLookupTimeout,
        check_tool_output_index_deadline,
        tool_output_root,
    )
    from ..memory_archive.control_plane import bound_tool_indexes
    from ..user_space import read_packed_tool_index
    from ..user_space.home_indexes import maintain_task_refs

    errors = {} if date_errors is None else date_errors
    days = _round_days(rounds, errors)
    wanted = frozenset(days)
    found: dict[str, dict[tuple, dict]] = {run_id: {} for run_id in wanted}
    unreadable = [f"{error['reason']}:{error['error_type']}" for error in errors.values()]
    observed: dict[str, dict] = {}
    deferred: set[str] = set()
    if not wanted:
        return {}, unreadable, observed, deferred
    floor = min(item["started_at"] for item in rounds if item["run_id"] in wanted) - margin_seconds
    wanted_bytes = frozenset(run_id.encode() for run_id in wanted)
    anchor = Path(owner_home).expanduser().resolve(strict=False)
    marks = marks if isinstance(marks, dict) else {}

    # 函数用途: 外层查找预算沿用共享超时语义，扫描预算耗尽只延期未读完的来源。
    def expired():
        check_tool_output_index_deadline()
        return deadline is not None and time.monotonic() >= deadline

    # 函数用途: 散件和已归档的同名索引都按原调用身份过滤、去重和隔离超时。
    def collect(lines):
        occurrences = {}
        for raw in lines:
            if expired():
                return False
            try:
                row = json.loads(raw)
            # absent: 破损的索引行没有可归属的结构化调用，保留原文件并继续读取。
            except ValueError:
                continue
            try:
                if timed_out and _index_run_id(row, wanted) in timed_out:
                    continue
                parsed = _call_from_index_row(row, wanted)
            # absent: 无法解析的单行不能提供工具事实，不影响其余完整行。
            except ValueError:
                continue
            except ToolOutputIndexLookupTimeout:
                # 同一轮可能有多行，前面已读到的部分也不能结算。无法证明归属则按共享失败处理。
                if timed_out is None or not (run_id := _index_run_id(row, wanted)):
                    raise
                timed_out.add(run_id)
                deferred.add(run_id)
                continue
            if parsed is not None:
                run_id, call = parsed
                if not call["call_id"]:
                    digest = hashlib.sha256(json.dumps(row, sort_keys=True).encode("ascii")).hexdigest()
                    occurrences[digest] = occurrences.get(digest, 0) + 1
                    call["anonymous"] = f"{digest}.{occurrences[digest]}"
                found[run_id].setdefault(_observation_key(call), call)
        return not expired()

    if expired():
        return {task: [] for task in wanted}, unreadable, observed, set(wanted)
    invalid = set()
    bound = bound_tool_indexes(anchor, wanted, read_refs=maintain_task_refs, invalid=invalid,
                               run_folders=lambda task: _round_folders(anchor, task, days[task]))
    deferred.update(invalid)
    by_path = {path: run_id for run_id, path in bound.items()}
    for path in _round_index_paths(anchor, {key: dates for key, dates in days.items() if key not in invalid}, bound):
        if _sealed_before(path.name, floor):
            continue
        run_id = by_path.get(path)
        affected = wanted if run_id is None else (run_id,)
        if expired():
            deferred.update(affected)
            continue
        try:
            if run_id is not None and os.name != "nt":
                try:
                    descriptor = open_readonly_file_beneath(anchor, path.relative_to(anchor).parts)
                except FileNotFoundError:
                    packed, delayed = read_packed_tool_index(
                        path, floor=floor, max_bytes=None if allow_full_scan else track_bytes, expired=expired)
                    if delayed or (packed is not None and not collect(
                            _matching_lines(packed, packed.rfind(b"\n") + 1, wanted_bytes))):
                        deferred.add(run_id)
                    continue
            else:
                # absent: 部分平台没有禁止跟随链接的打开标志，沿用平台提供的只读标志
                descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            if run_id is not None:
                deferred.add(run_id)
            elif _SEALED_NAME.fullmatch(path.name):
                deferred.update(wanted)
            continue
        except OSError as exc:
            unreadable.append(f"{path.name}:{type(exc).__name__}")
            deferred.update(affected)
            continue
        try:
            info = os.fstat(descriptor)
            seen_at = time.time()
            if not stat.S_ISREG(info.st_mode) or info.st_mtime < floor:
                continue
            key = path.relative_to(anchor).as_posix() if path.is_relative_to(anchor) else str(path)
            tracked = info.st_size >= track_bytes
            start, keep = _scan_start(marks.get(key), info, descriptor, floor, rewind_bytes=rewind_bytes) if tracked \
                else (0, False)
            if tracked and start == 0 and not allow_full_scan:
                deferred.update(affected)
                continue
            lines, end = _scan_index_rows(descriptor, start, info.st_size, wanted_bytes, deadline=deadline)
            if lines is None or not collect(lines):
                deferred.update(affected)
                continue
            if tracked:
                observed[key] = _with_mark(marks.get(key) or {}, info, [seen_at, end, _anchor(descriptor, end)], keep=keep)
            if shared_cursor is not None and path == tool_output_root(anchor) / "index.jsonl":
                shared_cursor.update(stamp=list(cache_stat_signature(info)), end=end, anchor=_anchor(descriptor, end))
        except OSError as exc:
            unreadable.append(f"{path.name}:{type(exc).__name__}")
            deferred.update(affected)
        finally:
            os.close(descriptor)
    # 只有位置未明才可比较代次；预算不足、读错和身份冲突仍按原失败路径重查。
    missing = wanted - bound.keys() - deferred
    if unlocated is not None:
        unlocated.update(missing)
    else:
        deferred.update(run_id for run_id in missing if not found[run_id])
    return ({run_id: sorted(calls.values(), key=lambda call: call["at"]) for run_id, calls in found.items()},
            unreadable, observed, deferred)


# LLM: 只哈希常规文件且不跟随最后一级链接；超过上限、疑似凭据路径、读不到都返回空串；同一遍维护内缓存。
# 函数用途: 生成带缓存的文件内容 sha256 计算器，供指纹抽取使用。
def file_hasher(*, max_bytes: int = 4 * 1024 * 1024):
    cache = {}

    # 函数用途: 返回单个路径的内容 sha256，失败为空串。
    def digest(path: str, *, registered=None) -> str:
        if not path or _SECRET_PATH.search(path):
            return ""
        try:
            info = os.stat(path, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
                return ""
            signature = cache_stat_signature(info)
            if registered is not None:
                known = registered(path, signature)
                if known is not None:
                    return known
            if path in cache and cache[path][0] == signature:
                return cache[path][1]
            # absent: 系统可能不提供禁止跟随链接或非阻塞标志，仍在打开前后核实文件身份
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            try:
                if cache_stat_signature(os.fstat(descriptor)) != signature:
                    return ""
                hasher = hashlib.sha256()
                while chunk := os.read(descriptor, 1 << 20):
                    hasher.update(chunk)
                if cache_stat_signature(os.fstat(descriptor)) != signature:
                    return ""
                value = hasher.hexdigest()
                cache[path] = signature, value
                return value
            finally:
                os.close(descriptor)
        # keep: 文件已删除或不可读时保留命令路径，不沿用旧内容指纹
        except OSError:
            return ""

    return digest


class _RegistryObservations:
    # 函数用途: 记录当前预读页的文件身份和未能核验的登记，不持有文件句柄。
    def __init__(self):
        self.files = {}
        self.batch = 0
        self.incomplete = False


# 函数用途: 只在确有脚本内容可比时才枚举登记项，目录读失败不影响原始指纹。
def _script_hashes(owner_home, *, observed=None):
    from .script_store import ScriptStore

    class ObservedScripts(ScriptStore):
        # 函数用途: 在原锁内记录正文代次，分页预读后再交给调用者时文件可能已经变化。
        def _script_digest(self, view, name):
            try:
                entry = super()._script_digest(view, name)
                if entry is not None and entry[1] is not None:
                    path = entry[1]
                    observed.files[path] = view, cache_stat_signature(os.lstat(path)), observed.batch
                return entry
            except (OSError, ValueError, TypeError, KeyError):
                observed.incomplete = True
                raise

    try:
        store = ScriptStore if observed is None else ObservedScripts
        yield from store(owner_home).iter_code_hashes()
    # keep: 仅登记归属不可用，保留本轮工具调用、内容指纹和此前已核验的条目
    except (OSError, ValueError, TypeError, KeyError) as exc:
        if observed is not None:
            observed.incomplete = True
        _LOGGER.warning("ASSET_USAGE_SCRIPT_REGISTRY_UNAVAILABLE error=%s", type(exc).__name__)


# 函数用途: 给固化候选查重，同内容保留原 ID 排序中的首项。
def registered_script_hashes(owner_home) -> dict[str, str]:
    mapping = {}
    for digest, asset_id, _path, _size in _script_hashes(owner_home):
        mapping.setdefault(digest, asset_id)
    return mapping


# 函数用途: 正常发布看资产写代次，外部原地改写还须有子树代次作证。
def _script_revision(root):
    from ..capability.skill_learning_versions import managed_tree_revision
    from . import asset_generation_marker, asset_root_generation

    return (asset_root_generation(root, "scripts"), asset_generation_marker(root),
            managed_tree_revision(root, root / "scripts", register=False))


class _PassScripts:
    # 函数用途: 一次维护内各批共享同一个惰性迭代器，下一拍从新文件重新取证。
    def __init__(self, owner_home):
        self.owner = Path(owner_home).absolute()
        self.seen, self.files, self.observed = {}, {}, _RegistryObservations()
        self.entries = _script_hashes(self.owner, observed=self.observed)
        self._hash_file = file_hasher()
        self.revisions, self.recent = {}, {}
        self.checked = self.unverified = False

    # 函数用途: 只有新批第一次需要反查陌生摘要时才付复核开销。
    def begin_batch(self):
        self.observed.batch += 1
        self.checked = not self.files
        self.unverified = False

    # 函数用途: 查单个命令文件时才绑定本轮登记表，维护结束不循环引用整张表。
    def hash_file(self, path):
        return self._hash_file(path, registered=self._registered_file)

    # 函数用途: 命令直接指向登记入口时，按完整路径共用同一份已核验指纹。
    def _advance(self):
        for digest, asset_id, path, _size in self.entries:
            self.seen.setdefault(digest, {})[asset_id] = path
            if path is not None:
                view, signature, batch = self.observed.files.pop(path)
                if view.owner_home not in self.revisions:
                    self.revisions[view.owner_home] = _script_revision(view.owner_home)
                self.files[path] = digest, asset_id, view, signature
                if batch != self.observed.batch:
                    digest = self._current(path)
            yield digest, asset_id

    # 函数用途: 入口变化时撤销旧摘要的归属，用原来源重新核验这一项，保留同内容的其他登记。
    def _current(self, path, signature=None):
        digest, asset_id, view, previous = self.files[path]
        current = ""
        try:
            if signature is None:
                signature = cache_stat_signature(os.lstat(path))
            if previous == signature:
                return digest
            with view._hash_read():
                entry = view._script_digest(view, asset_id)
                if entry is not None and entry[1] == path and cache_stat_signature(os.lstat(path)) == signature:
                    current = entry[0]
        # keep: 入口变更后无法重新读取时保留脚本和命令，撤去过期归属并记录原因
        except (OSError, ValueError, TypeError, KeyError) as exc:
            _LOGGER.warning("ASSET_USAGE_SCRIPT_CHANGED id=%s error=%s", asset_id, type(exc).__name__)
        self.observed.files.pop(path, None)
        if not current:
            self.observed.incomplete = True
        self.files[path] = current, asset_id, view, signature
        if current != digest:
            if digest:
                self.seen[digest].pop(asset_id)
            if current:
                matches = self.seen.setdefault(current, {})
                matches[asset_id] = path
                # 原枚举按 ID 有序，只有改写加入已有组时才可能打乱顺序。
                if len(matches) > 1:
                    self.seen[current] = dict(sorted(matches.items()))
        return current

    # 函数用途: 路径形状只用于提前查找，只有原存储安全读出的确切入口才能省去一次打开。
    def _registered_file(self, path, signature):
        directory = Path(path).parent
        if directory.parent.name != "scripts":
            return None
        if path not in self.files:
            for _digest, asset_id in self._advance():
                if asset_id >= directory.name:
                    break
        return self._current(path, signature) if path in self.files else None

    # 函数用途: 优先复核曾命中的入口和已读的一页。无法证明整段未变时不签发负结论。
    def _recheck(self):
        from .workspace_assets import _ASSET_LIST_CHUNK_ROWS

        if self.checked or not self.files:
            return
        self.checked = True
        revisions = {root: _script_revision(root) for root in self.revisions}
        changed = {root for root, revision in revisions.items()
                   if revision[2] is None or revision != self.revisions[root]}
        if not changed:
            return
        paths = dict.fromkeys(self.recent)
        paths.update(dict.fromkeys(islice(self.files, _ASSET_LIST_CHUNK_ROWS)))
        for path in paths:
            if self.files[path][2].owner_home in changed:
                self._current(path)
        self.unverified = len(paths) < len(self.files)
        if not self.unverified:
            self.revisions = revisions

    # 函数用途: 副本命中也要核验原件，记录最近命中的一页以便新摘要优先反查。
    def _known(self, digest):
        from .workspace_assets import _ASSET_LIST_CHUNK_ROWS

        candidates = self.seen.get(digest)
        while candidates:
            asset_id = next(iter(candidates))
            path = candidates[asset_id]
            if path is None:
                return asset_id
            if self._current(path) == digest:
                self.recent.pop(path, None)
                self.recent[path] = asset_id
                if len(self.recent) > _ASSET_LIST_CHUNK_ROWS:
                    self.recent.pop(next(iter(self.recent)))
                return asset_id
        return ""

    # 函数用途: 新摘要也可能属于已经越过的登记。无法核全时用 None 区分未登记的空串。
    def lookup(self, digest):
        if asset_id := self._known(digest):
            return asset_id
        self._recheck()
        if asset_id := self._known(digest):
            return asset_id
        if self.unverified or (digest in self.seen and self.observed.incomplete):
            return None
        for code_hash, _asset_id in self._advance():
            if code_hash == digest:
                if asset_id := self._known(digest):
                    return asset_id
        return None if self.observed.incomplete else ""


# 函数用途: 旧版只有公共索引的用户，逐个根看第一项就能证明没有其他来源。
def _only_shared_sources(owner_home):
    from ..user_space import packed_runs_present

    try:
        if packed_runs_present(owner_home):
            return False
        for name in ("tasks", "runs", "audits"):
            root = Path(owner_home) / name
            try:
                if not stat.S_ISDIR(root.lstat().st_mode):
                    return False
                with os.scandir(root) as entries:
                    if next(entries, None) is not None:
                        return False
            # absent: 尚未创建的工作区根不可能有本地散件索引
            except FileNotFoundError:
                continue
    # keep: 查不明工作区是否为空时保留待核状态，不能用公共调用代替
    except OSError as exc:
        _LOGGER.warning("ASSET_USAGE_SOURCE_UNREADABLE error=%s", type(exc).__name__)
        return False
    return True


# 函数用途: 把上次已见、这次已轮转的调用按身份并回，当前可见的同一调用只取一次。
def _merge_observations(calls, state, invocations):
    if "observations" not in state:
        return calls
    seen = {_observation_key(call) for call in calls}
    offset = 0
    for previous in state["observations"]:
        end = offset + previous["n"]
        if _observation_key(previous) not in seen:
            records = invocations[offset:end]
            calls.append({**previous, "records": records, "cwd": records[0]["cwd"] if records else ""})
        offset = end
    return sorted(calls, key=lambda call: call["at"])


# 函数用途: 只保留调用身份、工具归属和对应的明细行数，指纹与显示字段只存一份。
def _observations(calls):
    return [{"call_id": call["call_id"], "tool": call["tool"], "at": call["at"], "exit_code": call["exit_code"],
             "parameters": call["parameters"] if call["tool"] in {"scripts", "workflows"} else {},
             "anonymous": call.get("anonymous"), "n": len(call["records"])} for call in calls]


# 函数用途: 只读取已有部分结论的轮次，复用调用明细主键，不在续点另存原始命令。
def _observed_invocations(conn, run_id):
    cursor = conn.execute("SELECT kind,fingerprint,path,content_sha256,args,label,cwd FROM usage_invocations "
                          "WHERE run_id=? ORDER BY seq", (run_id,))
    fields = [col[0] for col in cursor.description]
    return [dict(zip(fields, row, strict=True)) for row in cursor]


# 函数用途: 在使用账事务外完成命令分类与脚本归属，事务内再补同一快照的技能事件。
def build_round_rows(facts, calls, scripts, *, now, coverage=None) -> dict:
    invocations, usage, mix = [], {}, {"fixed_script": 0, "adhoc_inline": 0, "template": 0, "doc_read": 0}
    script_seen: dict[str, int] = {}
    unverified = []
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
        if "records" not in call:
            call["records"] = (classify_shell_call(call["command"], cwd=call["cwd"], workspace_root=call["cwd"],
                                                   hash_file=scripts.hash_file)
                               if tool in SHELL_TOOL_NAMES and call["command"] else [])
        if not call["records"]:
            continue
        shell_calls += 1
        for index, record in enumerate(call["records"]):
            asset_id = (scripts.lookup(record["content_sha256"])
                        if record["kind"] == "script" and record["content_sha256"] else "")
            if asset_id is None:
                unverified.append(record["content_sha256"])
                asset_id = ""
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
    target = facts.get("target")
    if target and target["kind"] in {"script", "workflow"} and target["asset_id"]:
        add_usage(target["kind"], target["asset_id"], "scheduled_target", failed=facts["status"] != "done")
    coverage = "pending" if unverified else coverage or ("complete" if calls else ("target" if target else "no_calls"))
    round_row = (facts["run_id"], facts["job_id"], facts["rule_id"], facts["status"], first_exit, facts["started_at"],
                 facts["ended_at"], facts["seconds"], len(calls), shell_calls, mix["fixed_script"], mix["adhoc_inline"],
                 mix["template"], mix["doc_read"], sum(count - 1 for count in script_seen.values()), coverage, now,
                 _EXTRACTOR, _target_text(target))
    usage_rows = [(facts["run_id"], kind, ref, source, facts["job_id"], facts["rule_id"], value["count"],
                   value["failures"], facts["status"], facts["ended_at"], value["label"][:64])
                  for (kind, ref, source), value in usage.items()]
    return {"round": round_row, "invocations": invocations, "usage": usage_rows, "outcomes": [],
            "unverified": unverified}


# 函数用途: 在最终写入事务内聚合技能使用，主动使用按每个技能和任务只记一次效果。
def _append_round_skills(built, facts, events):
    counts = {}
    for event in events:
        if event["event"] in _ACTIVE_SKILL_EVENTS:
            source = "active"
        elif event["event"] in _CARRIED_SKILL_EVENTS:
            source = "carried"
        else:
            continue
        key = event["skill_id"], source
        counts[key] = counts.get(key, 0) + 1
    for (skill_id, source), count in counts.items():
        built["usage"].append((facts["run_id"], "skill", skill_id, source, facts["job_id"], facts["rule_id"],
                               count, 0, facts["status"], facts["ended_at"], skill_id[:64]))
    if facts["status"] in {"done", "failed"}:
        outcome = "helped" if facts["status"] == "done" else "hurt"
        for skill_id in sorted(skill_id for skill_id, source in counts if source == "active"):
            built["outcomes"].append((skill_id, facts["run_id"], outcome, facts["ended_at"]))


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
        row = item["round"]
        if row[15] == "pending":
            # 保留 rowid，才不会在同一拍翻页时又读到自己刚写的待办。
            conn.execute("UPDATE usage_rounds SET first_exit=?,tool_calls=?,shell_calls=?,fixed_script=?,"
                         "adhoc_inline=?,template=?,doc_read=?,retries=?,extracted_at=?,extractor=? "
                         "WHERE run_id=? AND coverage='pending'", (row[4], *row[8:15], row[16], row[17], row[0]))
        else:
            conn.execute("INSERT OR REPLACE INTO usage_rounds VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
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


# 退避只有两档：到期的第三次失败才结束；墙钟大幅回拨时不让未来的戳卡死本轮。
def _lookup_delayed(state, now):
    until = state.get("retry_after")
    return type(until) in (float, int) and 0 < until - now <= 900.0


_ROUND_SNAPSHOT = (
    "r.rowid,coalesce(s.payload,c.payload),r.coverage,c.revision,c.checked_at,c.seen "
    "FROM usage_rounds AS r LEFT JOIN usage_state AS s ON s.key='lookup_retry:'||r.run_id "
    "LEFT JOIN usage_source_checks AS c ON c.run_id=r.run_id "
)


def _still_pending(conn, rounds):
    # 原锁外采集。补查迟到来源也核对原覆盖状态和代次，过期或被另一拍处理的快照不写。
    live = {}
    for start in range(0, len(rounds), 200):
        chunk = rounds[start:start + 200]
        rows = conn.execute("SELECT r.run_id," + _ROUND_SNAPSHOT +
                            f"WHERE r.run_id IN ({','.join('?' * len(chunk))})", [item["run_id"] for item in chunk])
        live.update((row[0], row[1:]) for row in rows)
    return [item for item in rounds if live.get(item["run_id"]) == item["snapshot"]]


def _defer_lookup(conn, run_id, now):
    key = "lookup_retry:" + run_id
    state = _state(conn, key, {})
    previous = state.get("attempts")
    attempts = previous + 1 if type(previous) is int and previous in (1, 2) else 1
    if attempts < 3:
        _save_state(conn, key, {**state, "attempts": attempts, "retry_after": now + 60.0 * attempts})
        return False
    # 超时没有调用事实。保留原调度状态，不生成 no_calls、目标调用或 skill 成败记录。
    conn.execute("UPDATE usage_rounds SET coverage='error',extracted_at=? WHERE run_id=? AND coverage='pending'",
                 (now, run_id))
    conn.execute("DELETE FROM usage_state WHERE key=?", (key,))
    return True


# LLM: 抽取在连接外完成（扫描索引、哈希文件），只有读标记与最后的写入进入短事务；skill 事件读与写同属一次连接。
#   扫描标记、已见调用和轮次行同一事务提交。来源未核全时只存已见的事实，保留 pending 供维护补齐。
# 函数用途: 抽取并写入一批轮次，返回本批统计。
def extract_rounds(owner_home, rounds, *, now=None, allow_full_scan=False, deadline=None, pending_only=False,
                   scripts=None) -> dict:
    from ..common.tool_output_paths import ToolOutputIndexLookupTimeout
    from ..memory_archive.control_plane import tool_index_source_revision
    from ..user_space.home_indexes import task_ref_lookup_scope

    current = time.time() if now is None else float(now)
    rounds = [item for item in rounds if item is not None]
    if not rounds:
        return {"rounds": 0, "calls": 0, "unreadable": [], "deferred": []}
    if scripts is None:
        scripts = _PassScripts(owner_home)
    elif scripts.owner != Path(owner_home).absolute():
        raise ValueError("脚本指纹属于其他用户，未开始抽取，请按本轮用户重新建立指纹表")
    scripts.begin_batch()
    observations, details, host_only, watching = {}, {}, set(), set()
    with usage_connection(owner_home) as conn:
        marks = _state(conn, "index_marks", {})
        # 尚无文件也是已经核对过的位置。后到的首个文件可能同时含新任务和旧任务的行。
        shared_cursor = None if _state(conn, "shared_cursor", {}) else {"stamp": None}
        for item in rounds:
            run_id = item["run_id"]
            if pending_only:
                snapshot = item["snapshot"]
            else:
                snapshot = conn.execute("SELECT " + _ROUND_SNAPSHOT + "WHERE r.run_id=?", (run_id,)).fetchone()
            state = _decode_state(snapshot[1], {}) if snapshot else {}
            if snapshot and snapshot[4] is not None:
                watching.add(run_id)
            if item.get("host_only") or state.get("host_only"):
                host_only.add(run_id)
            if "observations" in state:
                observations[run_id] = state
                details[run_id] = _observed_invocations(conn, run_id)
    timed_out, date_errors, unlocated = set(), {}, set()
    revision = tool_index_source_revision(task_ref_lookup_scope(owner_home))
    calls, unreadable, observed, deferred = collect_round_calls(
        owner_home, rounds, marks, allow_full_scan=allow_full_scan, deadline=deadline,
        timed_out=timed_out if pending_only else None, date_errors=date_errors, unlocated=unlocated,
        shared_cursor=shared_cursor)
    # 直跑也可能有散件或月包，只有查过规范运行工作区后才可单凭公共来源结算。
    shared_only = unlocated & host_only
    unlocated.difference_update(host_only)
    positive = {task for task in unlocated if calls[task]}
    if positive and _only_shared_sources(owner_home):
        unlocated.difference_update(positive)
    settled_checks = {item["run_id"] for item in rounds if pending_only and item["snapshot"][2] != "pending"}
    deferred.update(unlocated - settled_checks)
    timeouts = errors = 0
    if pending_only and any(calls.values()):
        # 工具索引读取期间另一拍可能已结算。先排除失效轮，再在落账时复核一次。
        with usage_connection(owner_home) as conn:
            rounds = _still_pending(conn, rounds)
    prepared, failed, partial, checks = {}, set(), {}, {}
    for item in rounds:
        run_id = item["run_id"]
        if (run_id in timed_out or run_id in date_errors
                or run_id in deferred and run_id not in unlocated and not calls.get(run_id)):
            continue
        try:
            merged = _merge_observations(calls[run_id], observations.get(run_id, {}), details.get(run_id, ()))
            # 发布账可能仅追加了其他任务。重新核完仍是同一批调用时，不重置本轮已等满的观察期。
            if (pending_only and run_id in watching and run_id in unlocated
                    and item["snapshot"][4] <= current - 900.0 and item["snapshot"][5] == len(merged)):
                deferred.discard(run_id)
            prepared[run_id] = build_round_rows(item, merged, scripts, now=current,
                                                coverage="pending" if run_id in deferred else None)
            if unverified := prepared[run_id]["unverified"]:
                deferred.add(run_id)
                partial[run_id] = {"reason": "script_attribution_unverified", "digests": unverified,
                                   "observations": _observations(merged)}
            elif run_id in unlocated:
                checks[run_id] = {"reason": "incomplete_sources", "observations": _observations(merged)}
            elif run_id in deferred:
                partial[run_id] = {"reason": "incomplete_sources", "observations": _observations(merged)}
            elif run_id in watching or run_id in shared_only:
                # 定位已核实或宿主已收口。保留调用身份，之后仅共享文件真的追加本轮时再合并。
                checks[run_id] = {"observations": _observations(merged), "host_only": run_id in host_only}
        except ToolOutputIndexLookupTimeout:
            if not pending_only:
                raise
            timed_out.add(run_id)
        except (OSError, ValueError, TypeError, LookupError, RuntimeError, ArithmeticError) as exc:
            _LOGGER.debug("ASSET_USAGE_ROUND_UNPARSEABLE error=%s", type(exc).__name__)
            failed.add(run_id)
            prepared[run_id] = build_round_rows(item, [], scripts, now=current, coverage="error")
    with usage_connection(owner_home) as conn:
        if pending_only:
            rounds = _still_pending(conn, rounds)
        skill_events = _round_skill_events(conn, [item["run_id"] for item in rounds
                                                 if item["run_id"] in prepared and item["run_id"] not in failed
                                                 and item["run_id"] not in deferred])
        if checks and shared_cursor:
            conn.execute("INSERT OR IGNORE INTO usage_state VALUES('shared_cursor',?)", (json.dumps(shared_cursor),))
        built = []
        for item in rounds:
            run_id = item["run_id"]
            if run_id in settled_checks and (run_id in deferred or run_id in failed or run_id in timed_out
                                             or run_id in date_errors):
                # 迟到来源核验失败不撤销已核实的旧结论。
                continue
            if not pending_only and (run_id in checks or run_id in partial):
                _insert_pending(conn, item, now=current)
                if not conn.execute("SELECT 1 FROM usage_rounds WHERE run_id=? AND coverage='pending'",
                                    (run_id,)).fetchone():
                    continue
            if run_id in checks:
                # NULL 不参加定位代次的两侧范围查询，只有公共索引的命中会把它标为待查。
                conn.execute("INSERT OR REPLACE INTO usage_source_checks VALUES(?,?,?,?,?)",
                             (run_id, revision if run_id in unlocated else None, prepared[run_id]["round"][8], current,
                              json.dumps(checks[run_id], sort_keys=True)))
                if run_id in deferred:
                    if run_id not in watching and (run_id in observations or pending_only and item["snapshot"][1]):
                        conn.execute("DELETE FROM usage_state WHERE key=?", ("lookup_retry:" + run_id,))
                    built.append(prepared[run_id])
                    continue
                if run_id in settled_checks and observations[run_id] == checks[run_id]:
                    continue
            elif run_id in watching:
                # 查找超时或读错不能丢掉已轮转的调用，退回原有延期通道时连同身份一起转交。
                if run_id in deferred or run_id in timed_out:
                    _save_state(conn, "lookup_retry:" + run_id, observations[run_id])
                conn.execute("DELETE FROM usage_source_checks WHERE run_id=?", (run_id,))
            if run_id in date_errors:
                # 保留原值和行号，沿用本轮查找状态保存原因，不再排队、不生成调用或技能结果。
                if not pending_only:
                    _insert_pending(conn, item, now=current)
                changed = conn.execute("UPDATE usage_rounds SET coverage='error',extracted_at=? "
                                       "WHERE run_id=? AND coverage='pending'", (current, run_id))
                if changed.rowcount:
                    _save_state(conn, "lookup_retry:" + run_id, date_errors[run_id])
                continue
            if run_id in partial:
                key = "lookup_retry:" + run_id
                if observations.get(run_id) == partial[run_id]:
                    continue
                _save_state(conn, key, partial[run_id])
                built.append(prepared[run_id])
                continue
            if run_id in deferred and run_id not in timed_out:
                _insert_pending(conn, item, now=current)
                continue
            if run_id in timed_out:
                timeouts += 1
                if _defer_lookup(conn, run_id, current):
                    errors += 1
                    deferred.discard(run_id)
                else:
                    deferred.add(run_id)
                continue
            if run_id not in failed:
                _append_round_skills(prepared[run_id], item, skill_events[run_id])
            built.append(prepared[run_id])
            if run_id in observations or run_id in host_only or (pending_only and item["snapshot"][1] is not None):
                conn.execute("DELETE FROM usage_state WHERE key=?", ("lookup_retry:" + run_id,))
        write_round_rows(conn, built)
        if observed:
            # 超过 8 天没有新标记的条目（文件已删除或换代）随这次写入一并丢弃，状态行大小有界。
            fresh = time.time() - 8 * 86400.0
            merged = {**_state(conn, "index_marks", {}), **observed}
            _save_state(conn, "index_marks", {key: value for key, value in merged.items()
                                              if isinstance(value, dict) and value.get("marks")
                                              and value["marks"][-1][0] >= fresh})
    settled = [item["round"] for item in built if item["round"][15] != "pending"]
    return {"rounds": len(settled), "calls": sum(row[8] for row in settled),
            "unreadable": unreadable[:8], "deferred": sorted(deferred),
            **({"lookup_timeouts": timeouts, "lookup_errors": errors} if timeouts else {})}


# LLM: 状态行是 JSON；坏值按缺省处理，不抛错。
# 函数用途: 读取一个维护续点。
def _state(conn, key, default):
    row = conn.execute("SELECT payload FROM usage_state WHERE key=?", (key,)).fetchone()
    return _decode_state(row[0], default) if row else default


def _decode_state(payload, default):
    try:
        value = json.loads(payload)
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


# 函数用途: 只续有效的时间和编号；坏续点在本事务撤销，从索引起点按原批量重查明细。
def _prune_position(conn, now):
    row = conn.execute("SELECT payload FROM usage_state WHERE key='prune'").fetchone()
    if row is not None:
        state = _decode_state(row[0], {})
        ended, run_id = state.get("ended_at"), state.get("run_id")
        if type(ended) in (float, int) and 0 <= ended <= now and isinstance(run_id, str):
            return ended, run_id
        _LOGGER.warning("ASSET_USAGE_INVALID_CURSOR key=prune action=restart_from_oldest")
        conn.execute("DELETE FROM usage_state WHERE key='prune'")
    return 0.0, ""


# LLM: 明细（单轮调用序列与逐指纹使用行）保留 invocation_days，按 (结束时间, run_id) 续点逐轮用主键删除；
#   轮次、资产使用行与 skill 事件/效果保留 aggregate_days，删轮次时一并删掉它残留的全部明细。
#   按时间索引定位过期行，同秒轮次从上一条的主键之后开始；每拍每类最多 limit 轮/行。
# 函数用途: 有界清理过期使用账。
def prune_usage(conn, *, now, invocation_days=31, aggregate_days=92, limit=2000) -> int:
    detail_cut, aggregate_cut = now - invocation_days * 86400.0, now - aggregate_days * 86400.0
    position = _prune_position(conn, now)
    removed = 0
    detail = conn.execute(
        "SELECT run_id,ended_at FROM usage_rounds WHERE (ended_at,run_id)>(?,?) AND ended_at>0 AND ended_at<? "
        "ORDER BY ended_at,run_id LIMIT ?",
        (*position, detail_cut, limit)).fetchall()
    for run_id, _ended in detail:
        conn.execute("DELETE FROM usage_source_checks WHERE run_id=?", (run_id,))
        removed += conn.execute("DELETE FROM usage_invocations WHERE run_id=?", (run_id,)).rowcount
        removed += conn.execute("DELETE FROM run_asset_usage WHERE run_id=? AND kind='fingerprint'", (run_id,)).rowcount
    if detail:
        state = {"ended_at": detail[-1][1], "run_id": detail[-1][0]}
        _save_state(conn, "prune", state)
    # 非正时间不能证明已到期，文本和越界的大数也不在这个时间区间内。
    for (run_id,) in conn.execute("SELECT run_id FROM usage_rounds WHERE ended_at>0 AND ended_at<? LIMIT ?",
                                  (aggregate_cut, limit)).fetchall():
        conn.execute("DELETE FROM usage_state WHERE key=?", ("lookup_retry:" + run_id,))
        conn.execute("DELETE FROM usage_source_checks WHERE run_id=?", (run_id,))
        for table in ("usage_invocations", "run_asset_usage", "usage_rounds"):
            removed += conn.execute(f"DELETE FROM {table} WHERE run_id=?", (run_id,)).rowcount
    # 镜像没有轮次行。指定只含镜像的时间索引，避免无统计信息时按前缀重扫全部镜像。
    removed += conn.execute(
        "DELETE FROM run_asset_usage WHERE rowid IN (SELECT rowid FROM run_asset_usage "
        "INDEXED BY run_asset_summary_expiry WHERE run_id>='summary:' "
        "AND run_id<'summary;' AND ended_at<? LIMIT ?)", (aggregate_cut, limit)).rowcount
    for table in ("usage_skill_events", "usage_skill_outcomes"):
        removed += conn.execute(f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} WHERE at<? LIMIT ?)",
                                (aggregate_cut, limit)).rowcount
    return removed


@dataclass
class _UsagePass:
    phase: str = "history_page"
    batch_size: int = 0
    failed_batch: int = 0
    cause: str = ""
    timeouts: int = 0
    errors: int = 0
    watch: dict | None = None


_ROUND_PAGE = "SELECT r.run_id,job_id,rule_id,status,started_at,ended_at,seconds,target," + _ROUND_SNAPSHOT


def _settle_sources(conn, ids, now):
    """只改覆盖结论。原调用和资产明细已落库，按同一事务中最新的技能镜像补齐效果。"""
    conn.execute("""UPDATE usage_rounds SET coverage=CASE WHEN tool_calls>0 THEN 'complete'
                    WHEN target<>'' THEN 'target' ELSE 'no_calls' END, extracted_at=?
                    WHERE run_id IN (SELECT value FROM json_each(?)) AND coverage='pending'""", (now, ids))
    conn.execute("""INSERT OR REPLACE INTO run_asset_usage
        SELECT r.run_id,'skill',e.skill_id,
               CASE WHEN e.event IN (SELECT value FROM json_each(?)) THEN 'active' ELSE 'carried' END AS source,
               r.job_id,r.rule_id,count(*),0,r.status,r.ended_at,substr(e.skill_id,1,64)
        FROM json_each(?) i CROSS JOIN usage_rounds r ON r.run_id=i.value
        CROSS JOIN usage_skill_events e ON e.task_id=r.run_id
        WHERE e.event IN (SELECT value FROM json_each(?)) GROUP BY r.run_id,e.skill_id,source""",
        (json.dumps(sorted(_ACTIVE_SKILL_EVENTS)), ids, json.dumps(sorted(_ACTIVE_SKILL_EVENTS | _CARRIED_SKILL_EVENTS))))
    conn.execute("""INSERT OR IGNORE INTO usage_skill_outcomes
        SELECT u.ref,u.run_id,CASE u.outcome WHEN 'done' THEN 'helped' ELSE 'hurt' END,u.ended_at
        FROM json_each(?) i CROSS JOIN run_asset_usage u ON u.run_id=i.value
        WHERE u.kind='skill' AND u.source='active' AND u.outcome IN ('done','failed')""", (ids,))


def _source_changes(owner_home, current, max_rounds, result, progress, cursor):
    from ..memory_archive.control_plane import tool_index_source_revision
    from ..user_space.home_indexes import maintain_task_refs, task_ref_lookup_scope

    scope = task_ref_lookup_scope(owner_home)
    # 大发布源逐片追平；不能因为跳过工具抽取就让定位游标停在原处。
    if scope.projection.is_file() and maintain_task_refs(scope, ()) is None:
        result["partial"] = True
        return []
    revision = tool_index_source_revision(scope)
    updated, touched = _shared_changes(scope.owner_root, cursor)
    progress.watch = {"revision": revision, "shared": updated.get("stamp")}
    with usage_connection(owner_home) as conn:
        if updated != cursor:
            # 与续点一起提交。若另一拍已先推进，不可把后来追加的行从待查范围抹掉。
            if _state(conn, "shared_cursor", {}) != cursor:
                result["partial"] = True
                return []
            if touched:
                conn.execute("UPDATE usage_source_checks SET revision='' WHERE checked_at<>? "
                             "AND run_id IN (SELECT value FROM json_each(?))", (current, json.dumps(sorted(touched))))
            _save_state(conn, "shared_cursor", updated)
            if updated.get("more"):
                result["partial"] = True
        # 一条语句比较全部待定位轮次。已结算的只从代次索引两端取发生变化的一页。
        rows = conn.execute("""
            SELECT r.run_id,r.tool_calls,(c.revision=? AND c.seen=r.tool_calls) AS unchanged
            FROM usage_rounds r CROSS JOIN usage_source_checks c ON c.run_id=r.run_id
            WHERE r.coverage='pending' AND c.checked_at<>?
              AND (c.checked_at<=? OR c.revision IS NOT ? OR c.seen<>r.tool_calls)
            UNION ALL SELECT * FROM (
                SELECT r.run_id,r.tool_calls,0
                FROM usage_source_checks c CROSS JOIN usage_rounds r ON r.run_id=c.run_id
                WHERE c.revision<? AND r.coverage IN ('complete','no_calls','target')
                UNION ALL
                SELECT r.run_id,r.tool_calls,0
                FROM usage_source_checks c CROSS JOIN usage_rounds r ON r.run_id=c.run_id
                WHERE c.revision>? AND r.coverage IN ('complete','no_calls','target')
                LIMIT ?)
            """, (revision, current, current - 900.0, revision, revision, revision, max_rounds + 1)).fetchall()
        settled = [run_id for run_id, _, unchanged in rows if unchanged]
        if settled:
            _settle_sources(conn, json.dumps(settled), current)
            result["rounds"] += len(settled)
            result["calls"] += sum(calls for _, calls, unchanged in rows if unchanged)
        changed = [run_id for run_id, _, unchanged in rows if not unchanged]
        if changed:
            if len(changed) > max_rounds:
                result["partial"] = True
            return conn.execute(_ROUND_PAGE + "WHERE r.run_id IN (SELECT value FROM json_each(?))",
                                (json.dumps(changed[:max_rounds]),)).fetchall()
    return []


def _usage_batches(owner_home, current, max_rounds, result, progress):
    # 新轮次先走原索引，历史库的旧待办也沿此游标分片取得首次比较依据。
    after = ()
    while True:
        with usage_connection(owner_home) as conn:
            seek = "AND (ended_at,r.rowid)<(?,?) " if after else ""
            pending = conn.execute(
                _ROUND_PAGE + "WHERE r.coverage='pending' AND c.run_id IS NULL " + seek +
                "ORDER BY ended_at DESC,r.rowid DESC LIMIT ?", (*after, max_rounds)).fetchall()
            last_page = not pending or len(pending) < max_rounds
            if last_page:
                watching = conn.execute("SELECT 1 FROM usage_source_checks LIMIT 1").fetchone()
                if watching:
                    cursor = _state(conn, "shared_cursor", {})
        if pending:
            yield pending
        if last_page:
            break
        after = (pending[-1][5], pending[-1][8])
    if watching:
        yield _source_changes(owner_home, current, max_rounds, result, progress, cursor)


def _record_failure(conn, *, now=None):
    previous = _state(conn, "maintenance_failure", {}).get("passes")
    count = previous + 1 if type(previous) is int and previous > 0 else 1
    state = {"passes": count}
    if now is not None:  # 只有共享路径发现失败才退避整个 owner 的抽取；历史入账与清理照常推进。
        state["retry_after"] = now + min(900.0, 60.0 * 2 ** min(count - 1, 4))
    _save_state(conn, "maintenance_failure", state)
    return count


def _log_failure(home, progress, error_type, *, count=None, event="ASSET_USAGE_MAINTENANCE_FAILED"):
    # 与 AutomaticStorageUpgrade._report 对齐；即使库本身失效，也不输出原路径、身份、轮号或异常正文。
    owner_ref = "unavailable"
    try:
        owner = home.owner_home_dir
        owner_ref = hashlib.sha256(os.fsencode(owner)).hexdigest()[:16]
        if count is None and usage_db_path(owner).is_file():
            with usage_connection(owner) as conn:
                count = _record_failure(conn)
    except Exception:  # noqa: BLE001 - 诊断失败不能覆盖原始错误，未知连续次数不伪报为 1。
        count = None
    _LOGGER.warning("%s error_type=%s owner_ref=%s phase=%s batch_size=%d consecutive_failures=%s "
                    "cause=%s lookup_timeouts=%d lookup_errors=%d", event, error_type, owner_ref,
                    progress.phase, progress.batch_size, count or "unavailable", progress.cause or "pass",
                    progress.timeouts, progress.errors)


# LLM: 每个 owner（local/main 与飞书 scoped owner 同一入口）的维护片：没有调度历史也没有使用账时什么都不建；
#   否则依次镜像 skill 事件与执行器运行、按调度历史补登记、抽取 pending 轮次（每批至多 max_rounds 轮且只扫一遍工具索引，批与批之间检查时限），
#   最后有界清理。返回值很小，会并入 maintenance.json。
# 函数用途: 为一个 owner 推进一片使用账维护。
def run_owner_usage_maintenance(home, *, now=None, max_rounds=512, max_seconds=5.0, backfill_days=7,
                                history_page=512, history_margin_seconds=600.0, _progress=None) -> dict:
    from ..common.tool_output_paths import TOOL_OUTPUT_INDEX_DEADLINE, ToolOutputIndexLookupTimeout

    progress = _progress or _UsagePass()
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
        failure = _state(conn, "maintenance_failure", {})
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
    progress.phase = "pending_extraction"
    pages = _usage_batches(owner_home, current, max_rounds, result, progress)
    scripts = _PassScripts(owner_home)
    while time.monotonic() < deadline:
        if _lookup_delayed(failure, current):
            break
        pending = next(pages, None)
        if not pending:
            break
        batch = [{"run_id": row[0], "job_id": row[1], "rule_id": row[2], "status": row[3], "started_at": row[4],
                  "ended_at": row[5], "seconds": row[6], "target": _target_from_text(row[7]), "snapshot": row[8:]}
                 for row in pending if row[9] is None or not _lookup_delayed(_decode_state(row[9], {}), current)]
        if not batch:
            continue
        progress.batch_size = len(batch)
        try:
            stats = extract_rounds(owner_home, batch, now=current, allow_full_scan=True, pending_only=True,
                                   scripts=scripts)
        except ToolOutputIndexLookupTimeout:
            # 枚举的是全批共享路径。不能拆批反复扫同一目录，也不能虚构逐轮失败或 no_calls。
            outer = TOOL_OUTPUT_INDEX_DEADLINE.get()
            progress.cause = ("shared_discovery" if outer is None else
                              "outer_deadline" if time.monotonic() >= outer else "context_discovery")
            progress.timeouts += 1
            progress.failed_batch = len(batch)
            break
        if stats.get("lookup_timeouts"):
            progress.cause = "round_lookup"
            progress.failed_batch = len(batch)
            progress.timeouts += stats["lookup_timeouts"]
            progress.errors += stats["lookup_errors"]
        result["rounds"] += stats["rounds"]
        result["calls"] += stats["calls"]
        if stats["unreadable"]:
            result["unreadable"] = stats["unreadable"]
        deferred = set(stats["deferred"])
        if any(item["snapshot"][2] != "pending" and item["run_id"] in deferred for item in batch):
            result["partial"] = True
    else:
        result["partial"] = True
    progress.phase = "prune"
    with usage_connection(owner_home) as conn:
        result["pruned"] = prune_usage(conn, now=current)
        if conn.execute("SELECT 1 FROM usage_rounds WHERE coverage='pending' LIMIT 1").fetchone():
            result["partial"] = True
        if progress.timeouts:
            count = _record_failure(conn, now=current if progress.cause != "round_lookup" else None)
        elif failure and not result["partial"] and _state(conn, "maintenance_failure", {}) == failure:
            conn.execute("DELETE FROM usage_state WHERE key='maintenance_failure'")
    if progress.timeouts:
        progress.phase, progress.batch_size = "pending_extraction", progress.failed_batch
        _log_failure(home, progress, "ToolOutputIndexLookupTimeout", count=count)
        result.update(lookup_timeouts=progress.timeouts, lookup_errors=progress.errors)
    return result


# LLM: owner 维护入口的隔离包装：任何异常只返回结构化错误码，不影响原留存维护的其它效果与状态写入。
# 函数用途: 在原 owner 维护拍里安全地推进使用账维护。
def run_owner_usage_maintenance_isolated(home, *, now=None) -> dict:
    progress = _UsagePass()
    try:
        return run_owner_usage_maintenance(home, now=now, _progress=progress)
    except Exception as exc:  # noqa: BLE001 - 派生使用账故障不能拖垮 owner 留存维护。
        _log_failure(home, progress, type(exc).__name__)
        return {"executed": False, "reason": "asset_usage_unavailable", "error_type": type(exc).__name__}


# LLM: 高频刷新的到期戳放在本 owner 使用账自己的状态表（usage_state 的 refresh 行），不放 maintenance.json：那里每次写都要在
#   维护锁内核对并抬 maintenance_epoch，会让进行中的留存回执失效、留存立即到期。先只读查戳，未到期零写入；到期时在同一个
#   写事务里复核并先写戳（RunSummaryIndex 原锁下的 CAS 认领，跨进程也只有一个刷新者），再跑与每日维护同一个有界维护片
#   （同一 5 s 预算）。戳先于维护写入，失败也等下一个间隔，不会每拍重试拖慢维护线程。interval<=0 表示只靠每日留存维护。
# 函数用途: 间隔到期时为一个 owner 刷新使用账；未到期、关闭、没有调度历史或出错时返回结构化结果，不抛异常。
def refresh_owner_usage_if_due(home, *, interval_seconds, now=None, max_seconds=5.0) -> dict:
    from ..memory_archive.control_plane import tool_index_source_revision
    from ..user_space.home_indexes import task_ref_lookup_scope

    current = time.time() if now is None else float(now)
    if type(interval_seconds) not in (int, float) or not interval_seconds > 0:
        return {"executed": False, "reason": "disabled"}
    progress = _UsagePass()
    try:
        owner_home = Path(home.owner_home_dir)
        try:
            info = Path(home.owner_scheduler_history_jsonl).stat()
        except FileNotFoundError:
            return {"executed": False, "reason": "no_scheduler_history"}
        if not stat.S_ISREG(info.st_mode):
            return {"executed": False, "reason": "no_scheduler_history"}
        # 调度历史自上次完整刷新以来没有追加或改写时零写入；技能/执行器镜像与时间窗修剪仍由每日留存维护推进。
        #   未到间隔但历史已变时带changed，网关据此再来这个owner；只有完整跑完的一片才记下历史签名。
        source = [info.st_size, info.st_mtime_ns]
        stamp = _stored_state(owner_home, "refresh")
        stamp = stamp if isinstance(stamp, dict) else {}
        last = stamp.get("at")
        if type(last) is float and 0 <= current - last < interval_seconds:
            return {"executed": False, "reason": "not_due", **({"changed": True} if stamp.get("source") != source else {})}
        if stamp.get("source") == source:
            # 仅有未定位过的轮次才需继续观察，迟到的工作区发布不一定伴随新调度历史。
            watch = stamp.get("watch")
            if not watch:
                return {"executed": False, "reason": "unchanged"}
            if isinstance(watch, dict) and watch.get("shared") == _shared_stamp(owner_home):
                revision = watch.get("revision")
                if revision is None or revision == tool_index_source_revision(task_ref_lookup_scope(owner_home)):
                    return {"executed": False, "reason": "unchanged"}
        with usage_connection(owner_home) as conn:
            last = _state(conn, "refresh", {}).get("at")
            if type(last) is float and 0 <= current - last < interval_seconds:
                return {"executed": False, "reason": "not_due", "changed": True}
            _save_state(conn, "refresh", {"at": current})
        result = run_owner_usage_maintenance(home, now=current, max_seconds=max_seconds, _progress=progress)
        if result.get("executed") and not result.get("partial"):
            with usage_connection(owner_home) as conn:
                # 首批全由宿主收口时，取页之初尚无观察记录，沿用抽取实际读到的公共文件代次。
                if progress.watch is None:
                    check = conn.execute("SELECT revision FROM usage_source_checks "
                                         "ORDER BY revision DESC LIMIT 1").fetchone()
                    if check:
                        progress.watch = {"revision": check[0], "shared": _state(conn, "shared_cursor", {}).get("stamp")}
                _save_state(conn, "refresh", {"at": current, "source": source,
                                              **({"watch": progress.watch} if progress.watch else {})})
        return result
    except Exception as exc:  # noqa: BLE001 - 派生使用账故障不能拖垮所在的维护拍。
        _log_failure(home, progress, type(exc).__name__, event="ASSET_USAGE_REFRESH_FAILED")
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
