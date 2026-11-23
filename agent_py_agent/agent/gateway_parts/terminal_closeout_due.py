"""S1-3：终态收尾的耐久 due 账。

worker 在 2 s 收尾期限内没能结清已留存的终答时，登记一条 due 记录并即时唤醒恢复车道；车道按到期先后取有界的
工作页做定向收尾，页外的余量留在盘上。失败项持久化下次重试时间，连续失败达到阈值的毒记录改按独立的长间隔重试。
每个故障域（请求 owner）的记录数有上限：达到上限只拒绝该域新增的 due 承诺，原意图仍在、由全量恢复扫描兜底，其他
owner 照常登记。due 记录只是提示：权威仍是 processing 记录与终态意图，定向收尾复用全量恢复的单条路径与 attempt 围栏。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..common.json_io import write_private_json_file_atomic_unlocked
from ..observability import health_metrics

logger = logging.getLogger(__name__)

_SCHEMA = "gateway_terminal_closeout_due.v1"
_DIRECTORY = "terminal_closeout_due"
# 每次定向收尾最多处理的到期记录条数（有界工作页）；页外余量留在盘上，下一步再取。
_DUE_PAGE_RECORDS = 32
# 单个故障域（请求 owner）可挂的 due 记录上限；达到上限后该域新增延期只留原意图，由全量恢复扫描兜底。
_DUE_DOMAIN_LIMIT_RECORDS = 256
# 全部故障域合计的 due 记录上限，限住索引内存与每次扫描的读量。
_DUE_TOTAL_LIMIT_RECORDS = 2048
# 定向收尾未结清后的首个重试间隔秒数，按连续未结清次数翻倍。
_DUE_RETRY_BASE_SECONDS = 1.0
# 普通重试间隔的封顶秒数。
_DUE_RETRY_MAX_SECONDS = 60.0
# 连续未结清达到这个次数即视为毒记录，改按独立的长间隔重试，不占普通记录的工作页。
_DUE_POISON_ATTEMPT_COUNT = 6
# 毒记录的重试间隔秒数。
_DUE_POISON_RETRY_SECONDS = 600.0
# 同一故障域“已达上限”告警的最短间隔秒数，避免故障风暴刷屏。
_DUE_CAP_LOG_INTERVAL_SECONDS = 60.0

_LOCK = threading.Lock()
_WAKERS: dict[str, set[Callable[[], object]]] = {}
_INDEXES: dict[str, _DueIndex] = {}
_CAP_LOGGED: dict[tuple[str, str], float] = {}


# 类用途: 一条已到期、等待定向收尾的延期记录。
@dataclass(frozen=True, slots=True)
class DueCloseout:
    name: str
    request_id: str
    attempt_id: str
    failures: int


# 类用途: 本进程对某个 spool 根的 due 账索引：只缓存已解析的记录，记录内容只由本进程的车道改写。
class _DueIndex:
    def __init__(self) -> None:
        self.records: dict[str, dict] = {}
        self.stamp: int | None = None
        self.dirty = True


def _root_key(paths) -> str:
    return str(Path(paths.root).resolve())


def _directory(paths) -> Path:
    return Path(paths.root) / _DIRECTORY


def _domain_key(domain: str) -> str:
    return hashlib.sha256(domain.encode()).hexdigest()[:16]


def _record_name(domain: str, request_id: str, attempt_id: str) -> str:
    key = hashlib.sha256(json.dumps([request_id, attempt_id], ensure_ascii=False).encode()).hexdigest()
    return f"{_domain_key(domain)}-{key}.json"


def _names(directory: Path) -> list[str]:
    try:
        with os.scandir(directory) as entries:
            return [entry.name for entry in entries if entry.name.endswith(".json") and not entry.name.startswith(".")]
    except FileNotFoundError:
        return []


# LLM: 登记失败（容量、磁盘、权限）只降级为全量扫描兜底，绝不抛给收尾调用方；原终态意图不受影响。
# 函数用途: 为已留存终答但未结清的请求登记一条 due 记录并唤醒恢复车道，返回登记结果。
def note_deferred_terminal_closeout(paths, payload) -> str:
    try:
        request_id = str(payload.get("id") or "")
        attempt_id = str(payload.get("execution_attempt_id") or "")
        if not request_id or not attempt_id:
            return _counted("unidentified")
        domain = str(payload.get("owner_id") or "")
        directory = _directory(paths)
        name = _record_name(domain, request_id, attempt_id)
        if (directory / name).exists():
            outcome = "present"
        else:
            names = _names(directory)
            prefix = _domain_key(domain) + "-"
            if sum(1 for item in names if item.startswith(prefix)) >= _DUE_DOMAIN_LIMIT_RECORDS:
                return _counted(_capped(paths, domain, "domain_capped"))
            if len(names) >= _DUE_TOTAL_LIMIT_RECORDS:
                return _counted(_capped(paths, "", "total_capped"))
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            now = time.time()
            write_private_json_file_atomic_unlocked(directory / name, {
                "schema_version": _SCHEMA, "request_id": request_id, "execution_attempt_id": attempt_id,
                "domain": domain, "deferred_at": now, "next_retry_at": now, "failures": 0, "poison": False,
                "last_outcome": "deferred",
            })
            outcome = "noted"
        with _LOCK:
            index = _INDEXES.get(_root_key(paths))
            if index is not None:
                index.dirty = True
        _wake(paths)
        return _counted(outcome)
    except Exception:
        logger.warning("GATEWAY_TERMINAL_CLOSEOUT_DUE_NOTE_FAILED", exc_info=True)
        return _counted("unavailable")


def _counted(outcome: str) -> str:
    health_metrics.TERMINAL_CLOSEOUT.add(f"deferred_{outcome}")
    return outcome


def _capped(paths, domain: str, outcome: str) -> str:
    key = (_root_key(paths), domain)
    now = time.monotonic()
    with _LOCK:
        last = _CAP_LOGGED.get(key)
        report = last is None or now - last >= _DUE_CAP_LOG_INTERVAL_SECONDS
        if report:
            _CAP_LOGGED[key] = now
    if report:
        logger.warning("GATEWAY_TERMINAL_CLOSEOUT_DUE_CAPPED outcome=%s domain_key=%s", outcome,
                       _domain_key(domain) if domain else "-")
    return outcome


def _wake(paths) -> None:
    with _LOCK:
        callbacks = tuple(_WAKERS.get(_root_key(paths), ()))
    for callback in callbacks:
        try:
            callback()
        except Exception:
            logger.warning("GATEWAY_TERMINAL_CLOSEOUT_DUE_WAKE_FAILED", exc_info=True)


# 函数用途: 由恢复车道启动时登记唤醒回调，返回注销函数。
def register_deferred_closeout_waker(paths, callback: Callable[[], object]) -> Callable[[], None]:
    key = _root_key(paths)
    with _LOCK:
        _WAKERS.setdefault(key, set()).add(callback)

    def unregister() -> None:
        with _LOCK:
            callbacks = _WAKERS.get(key)
            if callbacks is not None:
                callbacks.discard(callback)
                if not callbacks:
                    _WAKERS.pop(key, None)

    return unregister


# LLM: 目录 mtime 未变且本进程没有新登记时只做一次 stat；有变化才补读新出现的记录，已缓存的不重读。坏记录只是提示，
#   删除后由全量恢复扫描兜底。返回按到期先后排的至多一页到期记录，以及距下一条未到期记录的秒数（账空时 None）。
# 函数用途: 取 due 账里已到期的有界工作页。
def due_terminal_closeouts(paths, *, now: float | None = None) -> tuple[list[DueCloseout], float | None]:
    directory = _directory(paths)
    key = _root_key(paths)
    with _LOCK:
        index = _INDEXES.setdefault(key, _DueIndex())
    try:
        stamp = directory.stat().st_mtime_ns
    except FileNotFoundError:
        stamp = None
    with _LOCK:
        rescan = index.dirty or stamp != index.stamp
        if rescan:
            # 先清标记再列目录：列目录之后才到的登记会重新置位，下一步补读。
            index.dirty = False
            index.stamp = stamp
            known = set(index.records)
    if rescan:
        names = set(_names(directory)) if stamp is not None else set()
        fresh = {}
        for name in sorted(names - known):
            record = _read_record(directory / name)
            if record is None:
                (directory / name).unlink(missing_ok=True)
                continue
            fresh[name] = record
        with _LOCK:
            for name in known - names:
                index.records.pop(name, None)
            index.records.update(fresh)
    current = time.time() if now is None else now
    with _LOCK:
        items = list(index.records.items())
    due = sorted((float(record["next_retry_at"]), name) for name, record in items
                 if float(record["next_retry_at"]) <= current)
    records = dict(items)
    page = [_entry(name, records[name]) for _at, name in due[:_DUE_PAGE_RECORDS]]
    return page, _next_wait(records.values(), current)


def _next_wait(records, now: float) -> float | None:
    times = [float(record["next_retry_at"]) for record in records]
    return max(0.0, min(times) - now) if times else None


# 函数用途: 返回本进程索引里距下一条到期记录的秒数（不做 IO；账空时 None）。
def next_due_closeout_seconds(paths, *, now: float | None = None) -> float | None:
    with _LOCK:
        index = _INDEXES.get(_root_key(paths))
        records = None if index is None else list(index.records.values())
    if records is None:
        return None
    return _next_wait(records, time.time() if now is None else now)


# LLM: /status 的收尾水位（S0-5 表中的“收尾与停止”一行）：只读本进程索引与计数，不做 IO、不持业务锁。索引还没建
#   （本进程没有恢复车道）时 due 相关字段为 None，不用 0 冒充。
# 函数用途: 汇总 due 账深度、毒记录数、最老延期时长与收尾计数。
def closeout_watermark() -> dict:
    with _LOCK:
        loaded = bool(_INDEXES)
        records = [record for index in _INDEXES.values() for record in index.records.values()]
    now = time.time()
    watermark = {"instrumented": True, "counts": health_metrics.TERMINAL_CLOSEOUT.snapshot(),
                 "due_records": None, "poison_records": None, "oldest_deferred_seconds": None,
                 "next_due_seconds": None}
    if loaded:
        watermark.update(
            due_records=len(records),
            poison_records=sum(1 for record in records if record.get("poison")),
            oldest_deferred_seconds=round(max((now - float(record.get("deferred_at") or now)
                                               for record in records), default=0.0), 3),
            next_due_seconds=_next_wait(records, now),
        )
    return watermark


def _entry(name: str, record: dict) -> DueCloseout:
    return DueCloseout(name, record["request_id"], record["execution_attempt_id"], int(record["failures"]))


def _read_record(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("GATEWAY_TERMINAL_CLOSEOUT_DUE_UNREADABLE name=%s", path.name)
        return None
    if (not isinstance(value, dict) or value.get("schema_version") != _SCHEMA
            or not isinstance(value.get("request_id"), str) or not isinstance(value.get("execution_attempt_id"), str)
            or type(value.get("failures")) is not int or type(value.get("next_retry_at")) not in (int, float)):
        logger.warning("GATEWAY_TERMINAL_CLOSEOUT_DUE_UNREADABLE name=%s", path.name)
        return None
    return value


# 函数用途: 定向收尾已结清（或记录已不再归本账负责）时删除该 due 记录。
def settle_due_closeout(paths, entry: DueCloseout) -> None:
    (_directory(paths) / entry.name).unlink(missing_ok=True)
    with _LOCK:
        index = _INDEXES.get(_root_key(paths))
        if index is not None:
            index.records.pop(entry.name, None)
    health_metrics.TERMINAL_CLOSEOUT.add("drain_settled")


# LLM: 未结清（另一方正在收尾或抛错）都按连续次数指数退避并持久化下次重试时间；达到毒阈值后改按独立长间隔。
#   只记错误类型名，不记异常文本。写盘失败时只更新本进程索引，下次重启再按原记录重试。
# 函数用途: 推迟一条未结清的 due 记录。
def retry_due_closeout(paths, entry: DueCloseout, *, error: BaseException | None) -> None:
    with _LOCK:
        index = _INDEXES.get(_root_key(paths))
        record = None if index is None else index.records.get(entry.name)
    if record is None:
        return
    failures = int(record["failures"]) + 1
    poison = failures >= _DUE_POISON_ATTEMPT_COUNT
    delay = (_DUE_POISON_RETRY_SECONDS if poison
             else min(_DUE_RETRY_MAX_SECONDS, _DUE_RETRY_BASE_SECONDS * (2 ** (failures - 1))))
    updated = dict(record, failures=failures, poison=poison, next_retry_at=time.time() + delay,
                   last_outcome=type(error).__name__ if error is not None else "busy")
    path = _directory(paths) / entry.name
    with _LOCK:
        if index.records.get(entry.name) is record:
            index.records[entry.name] = updated
    health_metrics.TERMINAL_CLOSEOUT.add("drain_poisoned" if poison and not record.get("poison") else "drain_retried")
    try:
        if path.exists():
            write_private_json_file_atomic_unlocked(path, updated)
    except OSError:
        logger.warning("GATEWAY_TERMINAL_CLOSEOUT_DUE_RETRY_WRITE_FAILED name=%s", entry.name, exc_info=True)
