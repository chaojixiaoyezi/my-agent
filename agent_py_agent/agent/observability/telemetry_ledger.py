# LLM: 权威JSONL只追加，读投影须披露coverage；owner_home必须来自可信宿主。
# 模块用途: 保存脱敏工具调用，提供查询、时间过滤与工具耗时统计。
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import stat
import time
from dataclasses import asdict, dataclass, field
from itertools import islice
from pathlib import Path
from typing import Any

from agent_py_agent.agent.common.directory_lock import locked_private_directory
from agent_py_agent.agent.common.nofollow_fs import (
    _LAST_APPEND_PRE_STAMP,
    _portable_directory,
    _supports_dir_fd,
    append_volume_record_beneath,
    ensure_private_dir,
    last_append_pre_stamp,
    list_names_beneath,
    open_directory_beneath,
    open_private_lock_beneath,
    open_readonly_file_beneath,
    read_bytes_beneath,
    unlink_file_beneath,
    write_bytes_atomic_beneath,
)

from ..local_storage.owner_read_index import (
    _APPEND_WITNESS_FULL_PREFIX_BYTES,
    _INT64_MAX,
    _OWNER_INDEX_MAX_PAGE_ROWS,
    _OWNER_INDEX_MAX_ROW_BYTES,
    OwnerReadIndex,
    _stamp,
    note_owner_append,
    require_complete,
)
from ..workflows.models import redact_bearer_values

_RENAME_BY_DIR_FD = os.rename in os.supports_dir_fd

SCHEMA = "tool_call_telemetry.v1"
PARTS = ("data", "telemetry")
# 大于2 MiB的账本追加见证最多核验16 KiB头中尾历史窗口字节（<=2 MiB旧前缀整读核验全部锚点），新增记录另计。
_MAX_APPEND_WITNESS_READ_BYTES = 16 * 1024
# 工具遥测单卷封口前的最大字节数。
TELEMETRY_VOLUME_MAX_BYTES = 16 * 1024 * 1024
# 每个 owner 遥测目录允许保留的总字节数。
TELEMETRY_TOTAL_MAX_BYTES = 256 * 1024 * 1024
# 已封口遥测卷的最长保留天数。
TELEMETRY_RETENTION_DAYS = 30
# 同一进程两次检查遥测封口卷到期的最短间隔秒数。
_TELEMETRY_RETENTION_CHECK_INTERVAL_SECONDS = 3600.0
_SEALED = re.compile(r'^tool_calls\.(\d{19})\.jsonl$')
# 与遥测卷分开，发布预约不改变读投影观察的目录代次。
_RETENTION_CHECK_PARTS = ("data", ".tool_calls_retention_check")
_LOGGER = logging.getLogger(__name__)


# 函数用途: 在原路径校验和追加锁内写统计卷，断电残尾仍由下一次追加先封存。
def append_text_beneath(home, parts, text):
    append_volume_record_beneath(home, parts, text, seal_bytes=TELEMETRY_VOLUME_MAX_BYTES)


# LLM: 调用者必须持有原.telemetry.lock；换代只动同owner目录，不回写读索引或重读历史正文。
# 函数用途: 把活动卷封存并创建空的新卷，失败只告警，不能把已成功追加变成工具失败。
def _seal_active_volume(home):
    rotated = False
    try:
        if _RENAME_BY_DIR_FD:
            descriptor = open_directory_beneath(home, PARTS)
            try:
                stamp = time.time_ns()
                while True:
                    name = f'tool_calls.{stamp:019d}.jsonl'
                    try:
                        os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                    except FileNotFoundError:
                        break
                    stamp += 1
                os.rename('tool_calls.jsonl', name, src_dir_fd=descriptor, dst_dir_fd=descriptor)
                rotated = True
                # rename已提交：先补活动卷，后面的目录同步失败也不能跳过它。
                append_text_beneath(home, (*PARTS, 'tool_calls.jsonl'), '')
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        else:
            directory = _portable_directory(home, PARTS, create=False)
            stamp = time.time_ns()
            while (directory / f'tool_calls.{stamp:019d}.jsonl').exists():
                stamp += 1
            os.rename(directory / 'tool_calls.jsonl', directory / f'tool_calls.{stamp:019d}.jsonl')
            rotated = True
            append_text_beneath(home, (*PARTS, 'tool_calls.jsonl'), '')
    except OSError:
        _LOGGER.warning('遥测卷封存或目录同步失败，保留已完成的追加', exc_info=True)
    return rotated


def _seal_tool_jsonl_tail_unlocked(home, known_stamp=None) -> bool:
    """复用原 JSONL 封尾规则：完整对象补 LF，残尾先耐久留档再截断；只读既有行预算。"""
    parts = (*PARTS, 'tool_calls.jsonl')
    try:
        descriptor = open_readonly_file_beneath(home, parts)
    except FileNotFoundError:
        return False
    try:
        info = os.fstat(descriptor)
        stamp = _stamp(info)
        if not info.st_size or stamp == known_stamp:
            return False
        last = os.pread(descriptor, 1, info.st_size - 1)
        if not last:
            last = os.pread(descriptor, 1, info.st_size - 1)
        if len(last) != 1:
            raise OSError('tool telemetry tail point read was short; append not started')
        if last == b'\n':
            return False
        start = max(0, info.st_size - _OWNER_INDEX_MAX_ROW_BYTES - 1)
        suffix = os.pread(descriptor, info.st_size - start, start)
        if len(suffix) != info.st_size - start:
            raise OSError('tool telemetry tail read was short; append not started')
        split = suffix.rfind(b'\n') + 1
        if not split and start:
            # 超长残尾无法在一条记录预算内证明边界；封存原卷而不读取或丢弃它。
            _seal_active_volume(home)
            current = _append_stamp(home)
            if current is None or current[:2] == (info.st_dev, info.st_ino):
                raise OSError('tool telemetry oversized tail sealing failed; original source retained')
            return True
        end, tail = start + split, suffix[split:]
        try:
            completed = isinstance(json.loads(tail.decode('utf-8')), dict)
        except (ValueError, UnicodeError, RecursionError):
            completed = False
        writer = open_private_lock_beneath(home, parts)
        try:
            current = os.fstat(writer)
            if _stamp(current) != stamp:
                raise OSError('tool telemetry source changed during tail sealing; no truncation performed')
            if completed:
                os.lseek(writer, 0, os.SEEK_END)
                if os.write(writer, b'\n') != 1:
                    raise OSError('tool telemetry tail newline write was short; append not started')
            else:
                sidecar = (*PARTS, '.tool_calls.jsonl.torn-' + hashlib.sha256(tail).hexdigest())
                write_bytes_atomic_beneath(home, sidecar, tail)
                os.ftruncate(writer, end)
            os.fsync(writer)
        finally:
            os.close(writer)
    finally:
        os.close(descriptor)
    return False


# LLM: 元数据只从原owner锚定的目录读取；软链接、多链接和非普通文件不获得退休资格。
# 函数用途: 取得候选卷的字节数，不读取遥测正文。
def _volume_size(home, name):
    descriptor = open_readonly_file_beneath(home, (*PARTS, name))
    try:
        info = os.fstat(descriptor)
        return info.st_size if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 else None
    finally:
        os.close(descriptor)


def _reserve_retention_check_unlocked(home, *, now, force):
    """同一写锁内预约定期检查，跨进程共用期限，检查中断后到期重试。"""
    try:
        if not force:
            try:
                raw = read_bytes_beneath(home, _RETENTION_CHECK_PARTS, max_bytes=32)
                if raw is not None and 0 <= now - float(raw) < _TELEMETRY_RETENTION_CHECK_INTERVAL_SECONDS:
                    return False
            except ValueError:
                # 可丢弃的预约内容损坏时，按到期重建。
                pass
        write_bytes_atomic_beneath(home, _RETENTION_CHECK_PARTS, repr(now).encode('ascii'))
    except OSError:
        _LOGGER.warning('遥测追加已提交，封卷退休检查预约失败', exc_info=True)
        return force
    return True


def _sync_active_directory(home):
    descriptor = open_directory_beneath(home, PARTS)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _retention_stamp(home):
    if _supports_dir_fd():
        descriptor = open_directory_beneath(home, PARTS)
        try:
            info = os.fstat(descriptor)
        finally:
            os.close(descriptor)
    else:
        info = _portable_directory(home, PARTS, create=False).lstat()
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns


def _retire_sealed_volumes(home, *, now):
    """锁外枚举封卷；提交删除前用目录代次排除并发轮转或退休。"""
    try:
        stamp = _retention_stamp(home)
        volumes = []
        for name in list_names_beneath(home, PARTS):
            match = _SEALED.fullmatch(name)
            if match is None:
                continue
            try:
                size = _volume_size(home, name)
            except OSError:
                continue
            if size is not None:
                volumes.append((int(match[1]), name, size))
        volumes.sort()
        sealed_total = sum(size for _, _, size in volumes)
        if not volumes:
            return
        with _lock(home):
            if _retention_stamp(home) != stamp:
                return
            active = _append_stamp(home)
            total = sealed_total + (active[2] if active else 0)
            for stamp_ns, name, size in volumes[:128]:
                if total <= TELEMETRY_TOTAL_MAX_BYTES and stamp_ns / 1e9 >= now - TELEMETRY_RETENTION_DAYS * 86400:
                    break
                unlink_file_beneath(home, (*PARTS, name))
                total -= size
    except OSError:
        _LOGGER.warning('遥测封卷退休失败，保留其余卷待后续检查', exc_info=True)


# LLM: 结构化秘密整值替换，字符串先用公共规则脱敏再截断；未知对象不调用 repr。
# 函数用途: 生成有限且可序列化的参数摘要。
def _sanitize(value: Any, depth: int = 0) -> Any:
    if depth > 8:
        return "[TRUNCATED]"
    if isinstance(value, dict):
        return {str(k)[:200]: "[REDACTED]" if _sensitive(str(k), v) else _sanitize(v, depth + 1)
                for k, v in islice(value.items(), 50)}
    if isinstance(value, (list, tuple)):
        return [_sanitize(v, depth + 1) for v in value[:50]]
    if isinstance(value, str):
        return redact_bearer_values(value)[:200]
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return "[UNSUPPORTED]"


# LLM: 仅明确命名的整数 Token 计数豁免，真实 token 即使数字也遮蔽；保留 apiKey 兼容。
# 函数用途: 判断字段名是否需要整值脱敏。
def _sensitive(key, value):
    normalized = key.lower().replace("_", "").replace("-", "")
    if type(value) is int and normalized in {"maxtokens", "inputtokens", "outputtokens", "prompttokens", "completiontokens", "cachedtokens", "totaltokens", "tokencount"}:
        return False
    return any(k in normalized for k in ("apikey", "token", "password", "secret", "authorization", "cookie"))


# LLM: 非有限数和负数在持久化之前拒绝，不静默纠正遥测事实。
# 函数用途: 校验非负数值。
def _number(value):
    if (type(value) not in (float, int) or value < 0
            or (type(value) is float and not math.isfinite(value))
            or (type(value) is int and value > 2**63 - 1)):
        raise ValueError("expected finite nonnegative number")
    return value


# LLM: 创建子目录全程锚定规范 owner；锁在所有实例和进程中使用同一个名字。
# 函数用途: 返回写账临界区，不在构造或查询阶段创建目录。
def _lock(home):
    ensure_private_dir(home / "data" / "telemetry", canonical_root=home)
    return locked_private_directory(home, relative_parts=PARTS, lock_name=".telemetry.lock")


# 领域锁内固定no-follow单链接FD；旧前缀<=2 MiB整读供全部锚点核验，更大账本只读头4 KiB、中4 KiB、旧尾8 KiB及本次增量。
def _append_stamp(home, *, include_bytes=False, before_size=0):
    try:
        descriptor = open_readonly_file_beneath(home, (*PARTS, 'tool_calls.jsonl'))
    except FileNotFoundError:
        return (None, None) if include_bytes else None
    try:
        info = os.fstat(descriptor)
        if info.st_nlink != 1:
            return (None, None) if include_bytes else None
        stamp = _stamp(info)
        if not include_bytes:
            return stamp
        if not 0 <= before_size <= info.st_size:
            return stamp, None

        def window(start, stop):
            chunks = []
            while start < stop:
                piece = os.pread(descriptor, stop - start, start)
                if not piece:
                    return None
                chunks.append(piece)
                start += len(piece)
            return b''.join(chunks)

        if before_size <= _APPEND_WITNESS_FULL_PREFIX_BYTES:
            # 锁外异常增长不整读，交由增量长度核对撤销见证。
            if info.st_size - before_size > _APPEND_WITNESS_FULL_PREFIX_BYTES:
                return stamp, None
            raw = window(0, info.st_size)
            if raw is None:
                return stamp, None
        else:
            head_len = min(4096, before_size)
            mid_start = max(0, min(before_size - 4096, ((before_size // 2) // 1024) * 1024 - 1024))
            mid_len = min(4096, max(0, before_size - mid_start))
            tail_start = max(0, before_size - _MAX_APPEND_WITNESS_READ_BYTES // 2)
            head = window(0, head_len)
            if head is None:
                return stamp, None
            mid = window(mid_start, mid_start + mid_len)
            if mid is None:
                return stamp, None
            tail = window(tail_start, info.st_size)
            if tail is None:
                return stamp, None
            raw = (head, mid_start, mid, tail_start, tail)
        verify = os.fstat(descriptor)
        verify_stamp = _stamp(verify)
        if verify_stamp != stamp or verify.st_nlink != 1:
            return stamp, None
        return stamp, raw
    finally:
        os.close(descriptor)


# LLM: 禁止 NaN 持久化，字符串统一 UTF-8；不会自动脱敏非参数业务字段。
# 函数用途: 生成单行 JSON 文本。
def _encode(row):
    return json.dumps(row, ensure_ascii=False, allow_nan=False, sort_keys=True) + "\n"


TASK_CALL_SCHEMA = "task_call_telemetry.v1"
TASK_CALL_STATUSES = frozenset({"running", "succeeded", "failed", "paused", "cancelled"})


# LLM: task_id 直接参与文件名，禁止任何路径分隔和特殊目录段。
# 函数用途: 生成安全的任务 JSON 相对路径。
def _path(task_id):
    if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", task_id):
        raise ValueError("invalid task_id")
    return (*PARTS, "task_calls", task_id + ".json")


# LLM: 规范字段优先于输入/输出/缓存别名；缓存是输入子集不重复累加，显式total仍保留供应商口径。
# 函数用途: 规范化一轮或整个任务的 Token 用量。
def _usage(data):
    aliases = dict(prompt_tokens="input_tokens", completion_tokens="output_tokens", cached_tokens="cached_input_tokens")
    usage = {key: data.get(key, data.get(alias, 0)) for key, alias in aliases.items()}
    usage["total_tokens"] = data.get("total_tokens", usage["prompt_tokens"] + usage["completion_tokens"])
    for value in usage.values():
        if type(value) is not int or _number(value) < 0:
            raise ValueError("invalid token count")
    return usage


# LLM: 轮次不截断、不去重；每次 append 表示一个模型请求，重放幂等由调用方保证。
# 函数用途: 从完整轮次列表重算任务累计 Token。
def _sum_usage(rounds):
    total = _usage({})
    for row in rounds:
        usage = _usage(row.get("token_usage", row))
        for key in total:
            total[key] += usage[key]
    return total


def _public_task_metadata(row):
    """遥测默认头不是生命周期证明；没有显式来源时公开未知，绝不推导规范终态。"""
    if row is None:
        return None
    value = dict(row)
    value['status_source'] = row.get('status_source', 'legacy_record' if row.get('status') in TASK_CALL_STATUSES - {'running'} else 'unconfirmed')
    value['trigger_kind_source'] = row.get('trigger_kind_source', 'legacy_record' if row.get('trigger_kind') in {'monitor', 'workflow', 'plugin_api'} else 'unconfirmed')
    if value['status_source'] not in {'explicit_record', 'legacy_record', 'tool_calls'}:
        value['status'] = None
        value['status_source'] = 'unconfirmed'
    if value['trigger_kind_source'] not in {'explicit_record', 'legacy_record'}:
        value['trigger_kind'] = None
        value['trigger_kind_source'] = 'unconfirmed'
    fields = [key for key in ('status', 'trigger_kind') if value.get(key + '_source') == 'unconfirmed']
    if fields:
        value['lifecycle_notice'] = dict(
            code='TASK_TELEMETRY_LIFECYCLE_UNCONFIRMED', fields=fields,
            reason='这些字段是遥测头，未提供规范生命周期或触发来源证据；null 不表示工具执行失败。',
            next_action='取得对应原始 Gateway 请求的准确 request_id 后，调用 audit_records(topic="message_lifecycle", request_id="<准确请求ID>")；只有模型 attempt 标识时保持未确认，禁止重跑任务猜状态。')
    return value


def _task_summary_line(row):
    keys = ("task_id", "owner_id", "title", "status", "trigger_kind", "started_at", "ended_at")
    blob = _encode(redact_bearer_values({key: row[key] for key in keys}))
    if len(blob.encode('utf-8')) > _OWNER_INDEX_MAX_ROW_BYTES:
        raise ValueError('task summary exceeds index row budget')
    return blob


def validate_task_metadata(row, task_id):
    if not isinstance(row, dict) or row.get("schema") != TASK_CALL_SCHEMA or row.get("task_id") != task_id:
        raise ValueError("invalid task record")
    if (not isinstance(row.get('status'), str) or row['status'] not in TASK_CALL_STATUSES
            or not isinstance(row.get('trigger_kind'), str)
            or row['trigger_kind'] not in {'interactive', 'monitor', 'workflow', 'plugin_api'}):
        raise ValueError('invalid task status or trigger field')
    for key in ('status_source', 'trigger_kind_source'):
        if key in row and not isinstance(row[key], str):
            raise ValueError('invalid task metadata source field: ' + key)
    if (not isinstance(row.get('runs'), list) or any(not isinstance(run, dict) for run in row['runs'])
            or not isinstance(row.get('rounds'), list) or not isinstance(row.get('owner_id'), str)
            or not isinstance(row.get('mounted_assets'), dict) or not isinstance(row.get('root_run_id'), str)):
        raise ValueError('invalid task collection fields')
    _number(row['started_at'])
    ref = row.get('_rounds')
    if ref is not None:
        if (not isinstance(ref,dict) or type(ref.get('count')) is not int or ref['count']<0
                or not isinstance(ref.get('segments',[]),list)):
            raise ValueError('invalid task round reference')
        for part in (*ref.get('segments',()),ref):
            if (not isinstance(part,dict) or not isinstance(part.get('generation'),str)
                    or re.fullmatch('[0-9a-f]{64}',part['generation']) is None
                    or not isinstance(part.get('stamp'),list) or len(part['stamp'])!=5
                    or any(type(field) is not int for field in part['stamp']) or part['stamp'][2]<0
                    or part is not ref and type(part.get('end_sequence')) is not int):
                raise ValueError('invalid task round reference')
    return row


# LLM: 已有节点非空事实优先，轮次仅补空字段，不把模型调用终态冒充整个运行结束。
# 函数用途: 为新轮次补齐运行树节点和任务根编号。
def _append_model_run(row, data, *, runs_by_id=None):
    run_id = str(data.get("run_id") or "")
    row["root_run_id"] = row.get("root_run_id") or str(data.get("root_run_id") or "")
    if not run_id:
        return
    node = dict(run_id=run_id, parent_run_id=str(data.get("parent_run_id") or ""),
                root_run_id=str(data.get("root_run_id") or ""), model_name=str(data.get("model") or ""),
                status="running", started_at=float(data.get("started_at") or row.get("started_at") or 0.0),
                duration_ms=float(data.get("duration_ms") or 0.0))
    previous = (runs_by_id.get(run_id) if runs_by_id is not None
                else next((item for item in row["runs"] if item.get("run_id") == run_id), None))
    if previous is None:
        row["runs"].append(node)
        if runs_by_id is not None:
            runs_by_id[run_id] = node
    else:
        previous.update({key: value for key, value in node.items() if not previous.get(key)})


_TASK_ROUND_SCHEMA = "task_rounds.v1"


def _frame(generation, sequence, row):
    return dict(schema=_TASK_ROUND_SCHEMA, generation=generation, sequence=sequence, row=row)


# 长度由固定格式和摘要身份推导，不是新的容量或轮询参数。
_HEADER_BYTES = len(_encode(_frame("0" * 64, 0, None)).encode("utf-8"))


def _round_parts(task_id):
    path = _path(task_id)
    return (*path[:-1], path[-1][:-5] + ".rounds.jsonl")


def _validate_round(row):
    if not isinstance(row, dict):
        raise ValueError("invalid task round")
    _usage(row.get("token_usage", row))
    if "duration_ms" in row:
        _number(row["duration_ms"])


def _validate_frame(frame):
    if (not isinstance(frame, dict) or frame.get("schema") != _TASK_ROUND_SCHEMA
            or not isinstance(frame.get("generation"), str) or len(frame["generation"]) != 64
            or type(frame.get("sequence")) is not int or not 0 <= frame["sequence"] <= _INT64_MAX):
        raise ValueError("invalid task round frame")
    if frame["sequence"] == 0:
        if frame.get("row") is not None:
            raise ValueError("invalid task round header")
    else:
        _validate_round(frame.get("row"))


def _snapshot(home, task_id, parts=None):
    descriptor = open_readonly_file_beneath(home, parts or _round_parts(task_id))
    try:
        info = os.fstat(descriptor)
        raw = os.pread(descriptor, _HEADER_BYTES, 0)
        if len(raw) != _HEADER_BYTES:
            raise OSError("short task round header read")
        header = json.loads(raw)
        _validate_frame(header)
        if header["sequence"] != 0 or not raw.endswith(b"\n"):
            raise ValueError("invalid task round header")
        return header["generation"], [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    finally:
        os.close(descriptor)


def add_timeline_round(timeline: dict, data: dict) -> None:
    """沿轮次写入水位累计状态面需要的数值，同一个函数也支持旧源读取。"""
    started = data.get("started_at")
    if type(started) not in (int, float) or not math.isfinite(started) or started <= 0:
        return
    timeline.setdefault("first_started_at", started)
    timeline["model_rounds"] = timeline.get("model_rounds", 0) + 1
    for field, total in (("duration_ms", "model_total_ms"),
                         ("context_assembly_ms", "context_assembly_total_ms")):
        raw = data.get(field)
        if type(raw) in (int, float) and math.isfinite(raw) and raw >= 0:
            timeline[total] = timeline.get(total, 0.0) + round(float(raw), 1)


# LLM: 无文件返回空迭代，坏行显式抛错而非悄悄漏计；读 FD 锚定 no-follow 路径。
# 函数用途: 逐行读取账本，内存不随文件大小增长。
def _entries(home):
    try:
        descriptor = open_readonly_file_beneath(home, (*PARTS, "tool_calls.jsonl"))
    except FileNotFoundError:
        return
    with os.fdopen(descriptor, encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            if not isinstance(row, dict) or row.get("schema") != SCHEMA:
                raise ValueError("invalid telemetry record")
            yield row


# LLM: 筛选键是调用方合同，拼错拒绝；时间按 started_at 闭区间。
# 函数用途: 判断一条记录是否符合条件。
def _matches(row, filters):
    for key, expected in filters.items():
        if expected is None or expected == "":
            continue
        if key in {"since", "until", "min_duration_ms"}:
            actual = row["duration_ms" if key == "min_duration_ms" else "started_at"]
            if (actual > _number(expected)) if key == "until" else (actual < _number(expected)):
                return False
        elif row.get(key) != expected:
            return False
    return True


def _validate_offset_page(limit, cursor):
    if type(limit) is not int or type(cursor) is not int or min(limit, cursor) < 0:
        raise ValueError("invalid pagination")


# LLM: cursor 是过滤后的零基偏移，查询保持追加顺序；非法分页值显式拒绝。
# 函数用途: 从迭代器读取一个有界结果页。
def _page(rows, limit, cursor):
    _validate_offset_page(limit, cursor)
    return list(islice(rows, cursor, cursor + limit))


# LLM: nearest-rank 百分位用于完整保留的调用；非 ok 全部算失败，成功率为 0~1。
# 函数用途: 计算单工具统计。
def _stats(rows):
    durations = sorted(r["duration_ms"] for r in rows)
    total = len(rows)
    ok = sum(r["status"] == "ok" for r in rows)
    errors = {}
    for row in rows:
        if row["error_code"]:
            errors[row["error_code"]] = errors.get(row["error_code"], 0) + 1
    return dict(calls=total, succeeded=ok, failed=total - ok, success_rate=ok / total,
                avg_duration_ms=sum(durations) / total, p50_duration_ms=durations[math.ceil(total * .5) - 1],
                p95_duration_ms=durations[math.ceil(total * .95) - 1], max_duration_ms=durations[-1],
                last_called_at=max(r["started_at"] for r in rows), error_codes=errors)


# LLM: 字段保留工具调用的结构化关联身份；schema 固定，duration_ms 可由起止补算。
# 类用途: 单次工具调用记录。
@dataclass
class ToolCallRecord:
    call_id: str
    tool_name: str
    owner_id: str = ""
    task_id: str = ""
    run_id: str = ""
    parent_run_id: str = ""
    root_run_id: str = ""
    workflow_run_id: str = ""
    step_id: str = ""
    started_at: float = 0.0
    ended_at: float = 0.0
    duration_ms: float = 0.0
    status: str = "ok"
    error_code: str = ""
    args_summary: dict = field(default_factory=dict)
    output_bytes: int = 0
    artifact_ref: str = ""

    # LLM: 返回独立快照，调用方修改不会回写账本。
    # 函数用途: 输出带版本的字典。
    def to_dict(self):
        return {"schema": SCHEMA, **asdict(self)}


# LLM: 路径由可信调用方提供；类本身不接线执行器，不授予访问其他 owner 的权限。
# 类用途: 工具调用明细账本。
class ToolTelemetryLedger:
    # LLM: 构造不产生任何文件，空 owner_id 表示单 home 范围，不跨目录发现。
    # 函数用途: 绑定存储位置和可选 owner 身份。
    def __init__(self, owner_home, *, owner_id=""):
        self._home = Path(owner_home).absolute()
        self._owner_id = owner_id
        # 同home允许其他owner记录，owner只作精确查询谓词。
        self._read_index = OwnerReadIndex(self._home)
        self._verified_tail_stamp = None

    # LLM: 不修改输入对象；owner 冲突、非法状态和数值写前拒绝，写入使用进程锁。
    # 函数用途: 规范化并耐久追加调用记录。
    def record_tool_call(self, record):
        payload = record.to_dict() if isinstance(record, ToolCallRecord) else dict(record)
        if payload.pop("schema", SCHEMA) != SCHEMA:
            raise ValueError("unsupported schema")
        item = ToolCallRecord(**payload)
        if not isinstance(item.call_id, str) or not item.call_id or not isinstance(item.tool_name, str) or not item.tool_name:
            raise ValueError("call_id and tool_name required")
        if self._owner_id and item.owner_id not in ("", self._owner_id):
            raise ValueError("owner mismatch")
        item.owner_id = item.owner_id or self._owner_id
        if not isinstance(item.status, str) or item.status not in {"ok", "error", "denied", "timeout"}:
            raise ValueError("invalid status")
        for value in (item.started_at, item.ended_at, item.duration_ms, item.output_bytes):
            _number(value)
        if item.ended_at < item.started_at or type(item.output_bytes) is not int:
            raise ValueError("invalid timing or byte count")
        item.duration_ms = round(item.duration_ms or (item.ended_at - item.started_at) * 1000, 3)
        if not isinstance(item.args_summary, dict):
            raise ValueError("args_summary must be a dict")
        item.args_summary = _sanitize(item.args_summary)
        payload = _encode(item.to_dict()).encode('utf-8')
        with _lock(self._home):
            rotated = _seal_tool_jsonl_tail_unlocked(self._home, self._verified_tail_stamp)
            before = _append_stamp(self._home)
            _LAST_APPEND_PRE_STAMP.set(None)
            append_text_beneath(self._home, (*PARTS, "tool_calls.jsonl"), payload)
            pre_stamp = last_append_pre_stamp()
            if (before is None or before[2] == 0) and _RENAME_BY_DIR_FD:
                _sync_active_directory(self._home)
            after = _append_stamp(self._home)
            self._verified_tail_stamp = after
            sealed = after is not None and after[2] >= TELEMETRY_VOLUME_MAX_BYTES
            if sealed:
                rotated = _seal_active_volume(self._home) or rotated
                self._verified_tail_stamp = None
            now = time.time()
            check_retention = _reserve_retention_check_unlocked(self._home, now=now, force=rotated)
        # 索引见证是可丢弃的读侧优化。锁外只接受与锁内提交完全相同的 FD 快照。
        if before is not None and after is not None and not sealed:
            raw_after = None
            if after[2] - before[2] == len(payload) and (pre_stamp is None or pre_stamp == before):
                try:
                    observed, snapshot = _append_stamp(self._home, include_bytes=True, before_size=before[2])
                    if observed == after:
                        raw_after = snapshot
                except OSError:
                    _LOGGER.warning('遥测追加已提交，索引见证读取失败', exc_info=True)
            note_owner_append(self._home, (*PARTS, 'tool_calls.jsonl'), before, after, raw_after=raw_after)
        if check_retention:
            _retire_sealed_volumes(self._home, now=now)
        return item

    # LLM: 空字符串和None保持未指定口径，非空owner只匹配完全相同身份。
    # 函数用途: 校验公开过滤键并补充本账本owner谓词。
    def _query_filters(self, filters):
        allowed = {"task_id", "run_id", "workflow_run_id", "tool_name", "status", "error_code", "min_duration_ms", "since", "until"}
        if filters.keys() - allowed:
            raise ValueError("unknown filter")
        result = {key: value for key, value in filters.items() if value is not None and value != ''}
        if self._owner_id:
            result['owner_id'] = self._owner_id
        return result

    # LLM: 显式view固定来源代次和through；after_cursor绑定同一view及筛选，cursor保留旧偏移合同。
    # 函数用途: 查询带coverage的有限遥测页。
    def query_tool_calls_page(
        self, *, limit: int = 100, cursor: int = 0, view: dict[str, Any] | None = None,
        after_cursor: dict[str, Any] | None = None, task_id: str | None = None,
        run_id: str | None = None, workflow_run_id: str | None = None,
        tool_name: str | None = None, status: str | None = None,
        min_duration_ms: float | None = None, since: float | None = None, until: float | None = None,
        error_code: str | None = None, include_total: bool = True, scan_limit: int | None = None,
    ) -> dict[str, Any]:
        selected = self._query_filters({
            'task_id': task_id, 'run_id': run_id, 'workflow_run_id': workflow_run_id,
            'tool_name': tool_name, 'status': status, 'min_duration_ms': min_duration_ms,
            'since': since, 'until': until, 'error_code': error_code,
        })
        if view is None:
            view = self._read_index.advance('telemetry', (*PARTS, 'tool_calls.jsonl'))
            checkpoint = getattr(self._read_index, '_last_advance_checkpoint', None)
            if checkpoint and checkpoint['complete'] and checkpoint['sealed'] == checkpoint['through'] == checkpoint['stamp'][2]:
                self._verified_tail_stamp = checkpoint['stamp']
        return {**self._read_index.query(view, filters=selected, limit=limit, offset=cursor,
                                         after_cursor=after_cursor, include_total=include_total,
                                         scan_limit=scan_limit), 'view': view}

    def query_retained_tool_calls_page(
        self, *, limit=20, cursor='', task_id=None, run_id=None, workflow_run_id=None,
        tool_name=None, status=None, error_code=None, min_duration_ms=None,
        since=None, until=None, scan_limit=None,
    ):
        """原账本当前/封口卷的只读页；源游标独立于实例签名。"""
        import base64
        import hashlib

        filters = self._query_filters(dict(task_id=task_id, run_id=run_id, workflow_run_id=workflow_run_id,
            tool_name=tool_name, status=status, error_code=error_code, min_duration_ms=min_duration_ms,
            since=since, until=until))
        binding = hashlib.sha256(_encode([str(self._home), self._owner_id, filters, scan_limit]).encode()).hexdigest()
        from ..user_space.directory_paging import directory_page

        mode = _OWNER_INDEX_MAX_PAGE_ROWS if scan_limit is None else scan_limit
        if type(mode) is not int or not 1 <= mode <= _OWNER_INDEX_MAX_PAGE_ROWS:
            raise ValueError('invalid telemetry scan_limit')
        source, inner, position, pending, done = '', '', {}, [], False
        if cursor:
            try:
                if not isinstance(cursor, str) or len(cursor) > 32768:
                    raise ValueError()
                value = json.loads(base64.urlsafe_b64decode(cursor.encode()))
                if set(value) != {'binding', 'source', 'inner', 'position', 'pending', 'done'} or value['binding'] != binding:
                    raise ValueError()
                source, inner, position, pending, done = (value[key] for key in
                    ('source', 'inner', 'position', 'pending', 'done'))
                if (not isinstance(source, str) or not isinstance(inner, str) or not isinstance(position, dict)
                        or not isinstance(pending, list) or len(pending) > mode or type(done) is not bool):
                    raise ValueError()
                for name in [source, *pending]:
                    if name and name != 'tool_calls.jsonl' and (not isinstance(name, str) or _SEALED.fullmatch(name) is None):
                        raise ValueError()
            except (ValueError, TypeError, KeyError, AttributeError):
                raise ValueError('invalid retained telemetry cursor') from None
        def encode(next_source, next_inner):
            return base64.urlsafe_b64encode(_encode(dict(binding=binding, source=next_source,
                inner=next_inner, position=position, pending=pending, done=done)).encode()).decode()
        examined = 0
        if not source:
            if not pending and not done:
                names, position, done = directory_page(self._home, PARTS, position, mode)
                examined = position.pop('last_scanned', len(names))
                pending = [name for name in names if name == 'tool_calls.jsonl' or _SEALED.fullmatch(name)]
            source = pending.pop(0) if pending else ''
            if not source:
                return dict(rows=[], total_count=None, scanned=examined,
                    next_cursor=encode('', '') if not done else None,
                    coverage=dict(status='complete' if done else 'partial', reason='source_discovery'))
        page = self._read_index.query_readonly_page('telemetry', (*PARTS, source),
            filters=filters, limit=limit, cursor=inner, scan_limit=mode)
        next_inner = page['next_cursor']
        if next_inner:
            page['next_cursor'] = encode(source, next_inner)
        elif page['coverage']['status'] == 'complete':
            page['next_cursor'] = encode('', '') if pending or not done else None
        page['coverage']['source'] = source
        page['coverage']['retention_days'] = TELEMETRY_RETENTION_DAYS
        page['source_entries_scanned'] = examined
        return page

    # LLM: 原cursor为过滤后偏移，大页拆成同一固定view的SQL页，未知不转成成功空值。
    # 函数用途: 保持旧list返回合同及明确分页校验。
    def query_tool_calls(self, *, limit=100, cursor=0, **filters):
        _validate_offset_page(limit, cursor)
        rows, view, remaining, after = [], None, limit, None
        while True:
            page = require_complete(self.query_tool_calls_page(
                limit=min(remaining, 1000), cursor=cursor, view=view, after_cursor=after, **filters,
            ))
            rows.extend(page['rows'])
            view = page['view']
            count = len(page['rows'])
            remaining -= count
            cursor = 0
            after = page['next_cursor']
            if remaining <= 0 or count == 0 or after is None:
                return rows

    # LLM: owner过滤先于最后身份选择，其他owner同名调用不能遮蔽本owner。
    # 函数用途: 返回单次调用明细及覆盖报告。
    def get_tool_call_report(self, call_id, *, view=None):
        if not isinstance(call_id, str):
            raise ValueError('call_id must be a string')
        selected = self._query_filters({})
        selected['call_id'] = call_id
        if view is None:
            view = self._read_index.advance('telemetry', (*PARTS, 'tool_calls.jsonl'))
        result = self._read_index.query(view, filters=selected, limit=1, descending=True)
        return {'row': result['rows'][0] if result['rows'] else None,
                'coverage': result['coverage'], 'view': view}

    # LLM: 重复call_id取本owner最后一条，只有完整负查询才返回None。
    # 函数用途: 保持原单条明细接口，未知时抛结构异常。
    def get_tool_call(self, call_id):
        return require_complete(self.get_tool_call_report(call_id))['row']

    # LLM: 统计在固定view的SQL聚合中完成，不保存Python lifetime样本；计数、成功率、均值与最大值精确，
    #   p50/p95 来自按日对数分桶时相对误差不超过 1%，逐工具以 percentiles_approximate 标明。
    # 函数用途: 返回带coverage的工具统计报告（分位是否近似逐工具标明）。
    def aggregate_tool_stats_report(self, *, since=None, until=None, view=None):
        selected = self._query_filters({'since': since, 'until': until})
        if view is None:
            view = self._read_index.advance('telemetry', (*PARTS, 'tool_calls.jsonl'))
        return self._read_index.telemetry_rollup(view, filters=selected)

    # LLM: 旧字典只代表完整统计，不以零替代坏源、预算不足或busy。
    # 函数用途: 保持工具统计成功形状。
    def aggregate_tool_stats(self, *, since=None, until=None):
        return require_complete(self.aggregate_tool_stats_report(since=since, until=until))['value']


def _tool_call_projection_source_revision(home):
    """只读固定目录成员代次与当前卷身份；封口卷由原只追加/不可变写者通过成员变化发表。"""
    from ..common.nofollow_fs import _portable_directory, _supports_dir_fd

    owner = Path(home.owner_home_dir)
    def stamp(info):
        return [info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode), info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    def active_stamp(info):
        if info is not None and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise OSError(22, 'TELEMETRY_PROJECTION_SOURCE_UNSAFE', str(owner.joinpath(*PARTS, 'tool_calls.jsonl')))
        return stamp(info) if info is not None else None
    try:
        if not _supports_dir_fd():
            # 与原遥测写者共用逐级lstat的跨平台路径合同；不创建目录、不打开原账或索引。
            directory = _portable_directory(owner, PARTS, create=False)
            before = directory.lstat()
            try:
                active = (directory / 'tool_calls.jsonl').lstat()
            except FileNotFoundError:
                active = None
            result = [stamp(before), active_stamp(active)]
            if stamp(_portable_directory(owner, PARTS, create=False).lstat()) != result[0]:
                raise OSError(11, 'TELEMETRY_PROJECTION_SOURCE_CHANGED', str(directory))
            return result
        descriptor = open_directory_beneath(owner, PARTS, require_dir_fd=True)
    except FileNotFoundError:
        return ['missing']
    try:
        directory = os.fstat(descriptor)
        try:
            active = os.stat('tool_calls.jsonl', dir_fd=descriptor, follow_symlinks=False)
        except FileNotFoundError:
            active = None
        result = [stamp(directory), active_stamp(active)]
        if stamp(os.fstat(descriptor)) != result[0]:
            raise OSError(11, 'TELEMETRY_PROJECTION_SOURCE_CHANGED', str(owner.joinpath(*PARTS)))
        return result
    finally:
        os.close(descriptor)


def maintain_tool_call_projection_lane(request) -> dict:
    """每个既有维护tick先增量推进当前卷，再用剩余额度分页封口卷；绝不退役原账。"""
    from ..user_space.directory_paging import directory_page

    cursor = dict(request.cursor)
    result = dict(cursor=cursor, complete=False, items=0, bytes=0, errors=[])
    budget = request.budget
    if budget.max_items is None:
        budget = budget.capped(items=128, size=8388608, ms=1500)

    def exhausted():
        return budget.exhausted(result['items'], result['bytes'])

    def budget_exhausted():
        result['deferred_reason'] = 'budget_exhausted'
        return result

    if exhausted():
        return budget_exhausted()
    owner = Path(request.home.owner_home_dir)
    if cursor.get('phase', 'active') in {'packed', 'segments', 'tasks', 'tools', 'legacy_pack'}:
        # 同名 retire 通道（task_call_retention）的续点不属于本投影：丢弃后按成员代次重新定位，
        # 原 index generation/offset 仍由 OwnerReadIndex 续接；其余未知值照旧报错。
        cursor.clear()
    if cursor.get('phase', 'active') not in {'active', 'sealed'}:
        raise ValueError('INVALID_TELEMETRY_PROJECTION_PHASE')
    revision = _tool_call_projection_source_revision(request.home)
    membership = revision[0]
    active_identity = revision[1][:2] if len(revision) > 1 and revision[1] is not None else None
    previous_membership = cursor.get('source_membership_revision')
    completed = cursor.get('complete') is True
    anchor = cursor.get('sealed_anchor')
    removed_anchor = False
    if (membership != previous_membership and isinstance(anchor, str)
            and _SEALED.fullmatch(anchor)):
        try:
            _volume_size(owner, anchor)
        except FileNotFoundError:
            removed_anchor = True
    if (not isinstance(previous_membership, list) or previous_membership[:2] != membership[:2]
            or (completed and previous_membership != membership) or removed_anchor
            or cursor.get('active_identity', active_identity) != active_identity):
        # 目录替换、活动卷轮转或已知封口卷退休会改变续扫范围。
        cursor.pop('scan', None)
        cursor.pop('scan_membership_revision', None)
        cursor.pop('pending_seal', None)
        cursor.pop('pending_seal_scan', None)
        cursor.pop('sealed_anchor', None)
        cursor['phase'] = 'active'
    cursor.pop('complete', None)
    cursor.update(source_membership_revision=cursor.get('scan_membership_revision', membership),
                  active_identity=active_identity)

    def project(source):
        remaining_items = budget.max_items - result['items']
        remaining_bytes = None if budget.max_bytes is None else budget.max_bytes - result['bytes']
        remaining_ms = budget.remaining_ms()

        def operation():
            index = OwnerReadIndex(owner)
            view = index.advance('telemetry', (*PARTS, source),
                max_rows=remaining_items,
                max_bytes=8388608 if remaining_bytes is None else remaining_bytes,
                max_ms=1500 if math.isinf(remaining_ms) else max(1, int(remaining_ms)),
                skip_invalid_records=True, deadline=budget.deadline)
            return view, index._last_advance_work

        view, work = request.run_write(operation)
        result['items'] += work['items']
        result['bytes'] += work['bytes']
        result['errors'] = (result['errors'] + [
            {'code': 'TELEMETRY_RECORD_SKIPPED', 'record_code': error['code'],
             'offset': error['offset'], 'stop': error['stop']}
            for error in view.get('record_errors', [])])[:16]
        if (view['status'] not in {'complete', 'partial'} and len(result['errors']) < 16
                and not (source != 'tool_calls.jsonl' and view['reason'] == 'source_deleted')):
            result['errors'].append({'code': 'TELEMETRY_PROJECTION_UNAVAILABLE', 'reason': view['reason']})
        return view

    # 完成cursor只代表上一轮来源目录访问；原index generation/offset永远由OwnerReadIndex续接。
    active = project('tool_calls.jsonl')
    if active['status'] != 'complete':
        return budget_exhausted() if exhausted() else result
    while not exhausted():
        source = cursor.get('pending_seal')
        if source is not None:
            position = cursor.get('pending_seal_scan')
            if not isinstance(source, str) or _SEALED.fullmatch(source) is None or not isinstance(position, dict):
                raise ValueError('INVALID_TELEMETRY_PROJECTION_SOURCE')
            view = project(source)
            if view['status'] != 'complete' and view['reason'] != 'source_deleted':
                return budget_exhausted() if exhausted() else result
            cursor.pop('pending_seal')
            cursor['scan'] = cursor.pop('pending_seal_scan')
            if view['reason'] not in {'source_deleted', 'source_absent'}:
                cursor['sealed_anchor'] = source
            continue
        prior_scan = cursor.get('scan', {})
        if 'scan_membership_revision' not in cursor:
            cursor['scan_membership_revision'] = previous_membership if prior_scan else membership
            cursor['source_membership_revision'] = cursor['scan_membership_revision']
        names, position, done = directory_page(owner, PARTS, prior_scan, 1)
        scanned = position.pop('last_scanned', len(names))
        result['items'] += scanned
        cursor['phase'] = 'sealed'
        if names and _SEALED.fullmatch(names[0]):
            # 原 scan 仅保存已验证的边界，旧版忽略待处理字段时也会重新检查此卷。
            cursor.update(pending_seal=names[0], pending_seal_scan=position)
        else:
            cursor['scan'] = position
        if done:
            observed = _tool_call_projection_source_revision(request.home)[0]
            if cursor.pop('scan_membership_revision') != observed:
                # 原生续点缓存的目录项可能早于新卷。走到末尾后再按原预算复扫，避免覆盖缺口。
                cursor.pop('scan', None)
                result['deferred_reason'] = 'projection_source_changed'
                return result
            result['complete'] = True
            cursor['complete'] = True
            return result
        if not scanned:
            result['deferred_reason'] = 'directory_scan_pending'
            return result
    return budget_exhausted()


# 原维护调度消费可选只读来源代次协议；函数不授予写权，也不初始化投影数据库。
maintain_tool_call_projection_lane.maintenance_source_revision = _tool_call_projection_source_revision
