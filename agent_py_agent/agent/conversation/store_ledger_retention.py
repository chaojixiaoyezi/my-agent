# LLM: 仅消费正面退休证明；原发布、消费、guidance迁移和锁回收器均不修改，所有变更通过请求写门。
# 模块用途: 有界清理到期handled回执、移动归档和已清空回收站线程的guidance侧记录。
from __future__ import annotations

import hashlib
import json
import math
import os
import stat
import time
from collections import Counter
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

from ..common.json_io import read_json_object_report
from ..common.nofollow_fs import (
    _supports_dir_fd,
    open_directory_beneath,
    open_readonly_file_beneath,
)
from ..gateway_parts.io import (
    _ORPHAN_LOCK_MIN_AGE_SECONDS,
    _cleanup_orphan_lock_at,
    cleanup_orphan_lock_files,
    locked_file_transition,
    try_existing_file_transition_at,
)
from ..memory_store.retired_thread_journal import iter_retired_threads, retired_thread_state
from ..runtime_errors import DataCorruptionError
from ..user_space import kept_files
from ..user_space.directory_paging import directory_page
from ..user_space.storage_lanes import (
    STORAGE_LANE_CURSOR_MAX_BYTES,
    STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT,
    STORAGE_LANE_SLICE_BYTES,
    STORAGE_LANE_SLICE_ENTRIES,
    STORAGE_LANE_SLICE_MS,
    StorageLaneRequest,
)
from .ledger_gc import _LockWindow
from .models import WakeSignal
from .store_guidance_records import GuidanceOnceReceipt
from .store_layout import ConversationStorage
from .store_wake_publication import (
    WakeLocatorUnconfirmed,
    _frozen_pair,
    _stable_signal,
    has_task_responsibility_index,
    ordinary_wake_responsibility_guard,
    require_removed_task_locator,
    session_task_identity,
    settled_monitor_roots_unreferenced,
    signal_responsibility_guard,
)

# 未被永久幂等记录保护的已处理唤醒回执保留天数。
HANDLED_WAKE_RETENTION_DAYS = 14
# 仅移动归档在满足安全条件后的保留天数。
LEDGER_ARCHIVE_RETENTION_DAYS = 30
# 每批退休线程台账最多读取的物理行数。
LEDGER_GUIDANCE_JOURNAL_BATCH_ROWS = 64
# 只有上片实际解除了锁的非结束目录才能使用既有通道的扩展时间；单位毫秒。
# measured: 12-18 本机（6 路测试并发）2400 把旧转移锁实测每把 CPU 0.243 毫秒，35 毫秒约 144 把，落在每拍 128 项内
_TURN_STOCK_CPU_MS = 35
# measured: 在途 proof/unlink 与游标提交的收尾。12-18 本机同一实测每把墙钟 1.107 毫秒，5 毫秒容下在途一把与提交
_TURN_STOCK_FINISH_RESERVE_MS = 5
# 主记录按根逐阶段扫描，不能扫pending、attempts或replayed。
_PHASES = ("handled", "ledger_policies", "ledger_claims", "quarantine_archive", "quarantine_unreadable")


# LLM: 保护原因是局部控制流，不授予删除权或启动任何恢复写入。
# 类用途: 将一个候选明确保留并附上原因。
class _Keep(Exception):
    pass


# LLM: 字节或墙钟不足时保留当前续点，不吞掉可能已提交的删除计量。
# 类用途: 结束本片，下一片从同一候选重试。
class _SliceEnd(Exception):
    pass


# LLM: 回执只记录本片实际检查和unlink结果；游标由调用者推进，不写维护状态文件。
# 函数用途: 创建一个空的通道计量结果。
def _receipt(cursor: dict) -> dict:
    return {"cursor": cursor, "complete": False, "items": 0, "bytes": 0,
            "deleted_items": 0, "freed_bytes": 0, "protected": Counter(), "skipped": Counter(),
            "errors": [], "backlog": 0}


# LLM: 不能把布尔、NaN或无限大当处理完成时间；无合法时间才回退到双文件时间的较新值。
# 函数用途: 返回正的有限时间，非法值返回零。
def _timestamp(value) -> float:
    return float(value) if type(value) in (int, float) and 0 < value < math.inf else 0.0


# LLM: 比较读取前后完整文件指纹，文件被替换或改写时不得用旧内容授权unlink。
# 函数用途: 提取单链接普通记录的稳定指纹。
def _fingerprint(info) -> tuple:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


# LLM: 路径始终锚在同一owner内；每个删除都再次lstat，父级链接、硬链接和身份漂移均保留。
# 类用途: 共用安全读取、写门和物理释放计量，不引入持久状态。
class _LedgerPass:
    # LLM: 构造不创建目录或修账；独立helper使用自己的计量，lane共享本片计量和预算。
    # 函数用途: 绑定当前会话根及已有写门。
    def __init__(self, storage, now, run_write, *, owner=None, receipt=None, budget=None):
        self.storage = storage
        self.root = Path(storage.root)
        self.owner = self.root if owner is None else Path(owner)
        self.now = now
        self.run_write = run_write
        self.result = _receipt({}) if receipt is None else receipt
        self.budget = budget
        self.finished = False
        self.anchor = os.lstat(self.root) if os.path.lexists(self.root) else None

    # LLM: 一片至少办完一条。机器慢时单单一条就要超过一片的时间；半路停下来，下一片又从这一条的头上读起，后面的永远轮不到。
    # 函数用途: 这一片的时间用完了没有；还一条都没办完时不算。
    def out_of_time(self) -> bool:
        return self.finished and self.budget is not None and self.budget.remaining_ms() <= 0

    # 函数用途: 再读这么多字节，这一片装不装得下、来不来得及。
    def no_room_for(self, size) -> bool:
        return self.out_of_time() or self.budget is not None and self.result["bytes"] + size > self.budget.max_bytes

    # LLM: 逐级lstat而不是resolve；目录或叶不是预期类型时抛保护，不跟随另一owner的路径。
    # 函数用途: 返回owner内叶信息，明确不存在才返回None。
    def info(self, path, *, directory=False):
        relative = Path(path).relative_to(self.owner)
        if ".." in relative.parts:
            raise _Keep("unsafe_path")
        current = self.owner
        if not stat.S_ISDIR(os.lstat(current).st_mode):
            raise _Keep("unsafe_path")
        for component in relative.parts[:-1]:
            current /= component
            try:
                info = os.lstat(current)
            except FileNotFoundError:
                return None
            if not stat.S_ISDIR(info.st_mode):
                raise _Keep("unsafe_path")
        if self.anchor is not None and not os.path.samestat(self.anchor, os.lstat(self.root)):
            raise _Keep("root_changed")
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return None
        if directory:
            if not stat.S_ISDIR(info.st_mode):
                raise _Keep("unsafe_path")
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise _Keep("unsafe_path")
        return info

    def entry_info(self, path):
        if kept_files.active_ref(path) is not None:
            try:
                return kept_files.stat(path)
            except FileNotFoundError:  # absent: kept wake or dedupe entry is not present in runtime.db
                return None
        return self.info(path)

    # LLM: 单个JSON读取也服从字节/时间封顶；解析器不迁移；读取期间换inode或内容则保护。
    # 函数用途: 读一个安全普通JSON文件并计量，坏内容与缺失分开返回。
    def read(self, path, context):
        ref = kept_files.active_ref(path)
        if ref is not None:
            try:
                st = kept_files.stat_file(path)
            except FileNotFoundError:  # absent: 该回执已不存在
                return None, None
            if st.st_size > STORAGE_LANE_SLICE_BYTES:
                raise _Keep("oversize")
            if self.no_room_for(st.st_size):
                raise _SliceEnd
            body = kept_files.peek(ref.root, lambda conn: conn.execute(
                "SELECT body FROM kept_files WHERE family=? AND key=? AND revision=?",
                (ref.family.name, ref.key, st.revision),
            ).fetchone(), scope=ref.family.scope)
            if body is None:
                raise _Keep("changed")
            raw_bytes = ref.family.plain(body[0])
            self.result["bytes"] += st.st_size
            try:
                parsed = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                return None, st
            return (parsed if isinstance(parsed, dict) else None), st
        info = self.info(path)
        if info is None:
            return None, None
        if info.st_size > STORAGE_LANE_SLICE_BYTES:
            raise _Keep("oversize")
        if self.no_room_for(info.st_size):
            raise _SliceEnd
        report = read_json_object_report(path, context=context)
        self.result["bytes"] += info.st_size
        latest = self.info(path)
        if latest is None or _fingerprint(info) != _fingerprint(latest):
            raise _Keep("changed")
        return (None if report.load_error is not None else report.payload), info

    # LLM: 只在成功unlink后计物理释放；ENOENT是已消失而不是本片删除，其他错误原样传播。
    # 函数用途: 再核身份后删除单个普通文件。
    def unlink(self, path, expected):
        ref = kept_files.active_ref(path)
        if ref is not None:
            if not kept_files.delete_row_cas(path, expected_revision=expected.revision, durable=True, wait_ms=0):
                if kept_files.exists(path):
                    raise _Keep("changed")
                return

            def count_removed():
                self.result["deleted_items"] += 1
                self.result["freed_bytes"] += expected.st_size

            kept_files.after_commit(ref.root, count_removed, scope=ref.family.scope)
            return
        latest = self.info(path)
        if latest is None:
            return
        if _fingerprint(latest) != _fingerprint(expected):
            raise _Keep("changed")
        try:
            Path(path).unlink()
        except FileNotFoundError:
            return
        self.result["deleted_items"] += 1
        self.result["freed_bytes"] += latest.st_size

    # LLM: 状态异常只保护当前候选；所有错误路径owner相对且有界，不能伪装成已删除。
    # 函数用途: 收集保护、锁忙和I/O结果。
    def attempt(self, operation, candidate):
        try:
            status = operation(candidate)
        except BlockingIOError:
            status = "busy"
        except _Keep as error:
            status = "kept_" + str(error)
        self.finished = True
        if status == "busy":
            self.result["skipped"]["lock_busy"] += 1
        elif status == "not_due":
            self.result["skipped"]["not_due"] += 1
        elif status.startswith("kept_"):
            self.result["protected"][status[5:]] += 1
        return status

    # LLM: 坏handled不会因时间够长而删除；满30天只额外报错，保留原始恢复证据。
    # 函数用途: 添加一个owner相对的有界错误。
    def error(self, code, path):
        if len(self.result["errors"]) < STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT:
            self.result["errors"].append({"code": code, "path": str(Path(path).relative_to(self.owner))})

    # LLM: 只按原顶层WakeSignal解析，不用嵌套signal替代权威终态；坏handled_at按合同回退文件年龄。
    # 函数用途: 读取并核对一个handled信号和它的到期条件。
    def handled_record(self, path):
        raw, info = self.read(path, "conversation.ledger_retention.handled")
        if info is None:
            raise _Keep("missing")
        if raw is None:
            if max(info.st_mtime, info.st_ctime) <= self.now - LEDGER_ARCHIVE_RETENTION_DAYS * 86400:
                self.error("handled_wake_unreadable", path)
            raise _Keep("unreadable")
        try:
            signal = WakeSignal.from_dict({**raw, "handled_at": _timestamp(raw.get("handled_at"))})
        except (ValueError, TypeError, KeyError, OverflowError):
            raise _Keep("identity") from None
        if signal.wake_signal_id != path.stem or signal.status != "handled" or not signal.thread_id:
            raise _Keep("identity")
        handled_at = _timestamp(raw.get("handled_at")) or max(info.st_mtime, info.st_ctime)
        return signal, info, handled_at <= self.now - HANDLED_WAKE_RETENTION_DAYS * 86400

    # LLM: 旧格式同代/坏账/永久保护均不能删；不同代只释放旧handled，原v2纯校验器不执行迁移。
    # 函数用途: 返回可成对删除的dedupe及其指纹，否则只允许删旧handled。
    def dedupe_candidate(self, signal, *, published_only=False):
        if not signal.dedupe_key:
            return None, None
        path = self.storage.wake_dedupe_path(signal.thread_id, signal.dedupe_key)
        raw, info = self.read(path, "conversation.ledger_retention.dedupe")
        if info is None:
            return None, None
        if raw is None:
            raise _Keep("dedupe_unreadable")
        schema = raw.get("schema_version")
        if schema != "wake_dedupe.v2":
            raise _Keep("dedupe_schema")
        if published_only and raw.get("phase") != "published":
            raise _Keep("dedupe_unsettled")
        try:
            _, frozen = _frozen_pair(raw, signal.thread_id, signal.dedupe_key)
        except (DataCorruptionError, ValueError, TypeError, KeyError):
            raise _Keep("dedupe_identity") from None
        if frozen.wake_signal_id != signal.wake_signal_id:
            return None, None
        if _stable_signal(frozen) != _stable_signal(signal):
            raise _Keep("dedupe_identity")
        if raw["retain_handled"]:
            raise _Keep("retain_handled")
        return path, info

    # LLM: 预读排除无变更候选，写门内按原guard→dedupe锁顺序复读；dedupe必须先于handled删除。
    #   删前在同一门内补做mark_handled被打断的去定位（只删指向本唤醒的行），否则定位会指向已删回执。
    # 函数用途: 退休一个到期的handled回执，不触碰队列。
    def handled(self, name):
        path = self.storage.wake_handled_dir / name
        signal, _, due = self.handled_record(path)
        if not due:
            return "not_due"
        self.dedupe_candidate(signal)
        if session_task_identity(signal) is not None and not has_task_responsibility_index(self.storage):
            raise _Keep("task_index_unknown")

        # LLM: 每次只持一个信号的领域锁；重读身份和TTL，不因预读合格而信任旧文件。
        # 函数用途: 在写门和原发布锁内执行一次幂等退休。
        def operation():
            with signal_responsibility_guard(self.storage, signal, blocking=False), ExitStack() as locks:
                if signal.dedupe_key:
                    dedupe_path = self.storage.wake_dedupe_path(signal.thread_id, signal.dedupe_key)
                    self.entry_info(dedupe_path)
                    locks.enter_context(locked_file_transition(dedupe_path, blocking=False))
                current, info, due = self.handled_record(path)
                if current.to_dict() != signal.to_dict():
                    raise _Keep("changed")
                if not due:
                    return "not_due"
                for lane in ("urgent", "normal"):
                    if self.entry_info(self.storage.wake_queue_dir / lane / f"{current.wake_signal_id}.json") is not None:
                        raise _Keep("pending_present")
                dedupe_path, dedupe_info = self.dedupe_candidate(current)
                kept_ref = kept_files.active_ref(path)
                tx_ctx = (
                    kept_files.transaction(kept_ref.root, scope="user", durable=True, wait_ms=0)
                    if kept_ref is not None
                    else ExitStack()
                )
                with tx_ctx:
                    require_removed_task_locator(self.storage, current)
                    if dedupe_path is not None:
                        self.unlink(dedupe_path, dedupe_info)
                    self.unlink(path, info)
                return "retired_pair" if dedupe_path is not None else "retired"

        return self.run_write(operation)

    # LLM: 归档只按两个文件时间的较新值到期，硬链接和目录不产生删除权。
    # 函数用途: 检查一个移动归档是否已经满30天。
    def archived_info(self, path):
        info = self.info(path)
        if info is None:
            raise _Keep("missing")
        stamp = max(info.st_mtime, info.st_ctime)
        if not math.isfinite(stamp):
            raise _Keep("archive_time")
        return info, stamp <= self.now - LEDGER_ARCHIVE_RETENTION_DAYS * 86400

    # LLM: 预检排除新归档，写门内重核年龄和inode；ENOENT只视为已消失。
    # 函数用途: 清理一个policies/claims或unreadable移动归档。
    def archive(self, path, fd=None):
        info, due = self.archived_info(path)
        if not due:
            return "not_due"

        # LLM: 无其他领域读者的归档仍须在写门内按当前文件重新确认TTL。
        # 函数用途: 原地删除到期普通归档，不改任何内容。
        def operation():
            # unlink 还会按原路径重核含两个时间的完整指纹。目录换身时不拿新叶替旧叶。
            if fd is not None and _fingerprint(os.stat(path.name, dir_fd=fd, follow_symlinks=False)) != _fingerprint(info):
                raise _Keep("changed")
            self.unlink(path, info)
            return "retired"

        return self.run_write(operation)

    # LLM: 即便dedupe内容损坏也保护结案档；只有明确没有dedupe叶时才能删。
    # 函数用途: 核对归档顶层信号及仍存在的发布权威。
    def quarantine_record(self, path):
        raw, info = self.read(path, "conversation.ledger_retention.quarantine")
        if raw is None:
            raise _Keep("quarantine_unreadable")
        try:
            signal = WakeSignal.from_dict(raw)
        except (ValueError, TypeError, KeyError, OverflowError):
            raise _Keep("quarantine_identity") from None
        if signal.wake_signal_id != path.stem or signal.status != "failed_permanently" or not signal.thread_id:
            raise _Keep("quarantine_identity")
        if signal.dedupe_key:
            try:
                candidate = self.storage.wake_dedupe_path(signal.thread_id, signal.dedupe_key)
                if self.entry_info(candidate) is not None:
                    raise _Keep("quarantine_dedupe")
            except (OSError, ValueError, _Keep):
                raise _Keep("quarantine_dedupe") from None
        return signal, info

    # LLM: 原quarantine锁覆盖复读和主档/ledger删除；不列replayed，也不回放任何信号。
    # 函数用途: 删除没有dedupe引用的到期结案归档及其同名坏账。
    def quarantine(self, name):
        path = self.storage.wake_quarantine_archive_dir / name
        _, due = self.archived_info(path)
        if not due:
            return "not_due"
        signal, _ = self.quarantine_record(path)
        lock_path = self.storage.wake_quarantine_path(signal.wake_signal_id)
        self.info(lock_path)

        # LLM: 主档先删、同名ledger后删；任一未知身份保留，不向pending或重放次数写入。
        # 函数用途: 在既有quarantine转换锁内清除一份到期归档。
        def operation():
            with locked_file_transition(lock_path, blocking=False):
                _, due = self.archived_info(path)
                if not due:
                    return "not_due"
                current, info = self.quarantine_record(path)
                if current.to_dict() != signal.to_dict():
                    raise _Keep("changed")
                ledger_path = path.parent / "ledger" / name
                ledger_info = self.info(ledger_path)
                self.unlink(path, info)
                if ledger_info is not None:
                    self.unlink(ledger_path, ledger_info)
                return "retired"

        return self.run_write(operation)

    # LLM: 纯解析回执，绝不调用会回写迁移的GuidanceLedger.read_receipt；非线程、未结算都不删。
    # 函数用途: 读取并核对本批purged线程的已结算guidance。
    def guidance_record(self, path, thread_ids):
        raw, info = self.read(path, "conversation.ledger_retention.guidance")
        if raw is None:
            raise _Keep("guidance_unreadable")
        try:
            receipt = GuidanceOnceReceipt.from_dict(raw)
        except (DataCorruptionError, ValueError, TypeError, KeyError, OverflowError):
            raise _Keep("guidance_unreadable") from None
        if not receipt.dedupe_key or self.storage.guidance_dedupe_path(receipt.dedupe_key) != path:
            raise _Keep("guidance_identity")
        if receipt.entry.target_type != "thread" or receipt.entry.target_id not in thread_ids:
            raise _Keep("guidance_unrelated")
        if receipt.status not in {"consumed", "rejected"}:
            raise _Keep("guidance_unsettled")
        return receipt, info

    # LLM: turn索引必须完全相等；input索引必须同key；坏或未知格式索引均保留并阻止删回执。
    # 函数用途: 收集本回执可删除的精确引用，先读完再执行第一处unlink。
    def guidance_references(self, receipt):
        metadata = receipt.entry.metadata
        turn = str(metadata.get("expected_turn_id") or "").strip()
        input_id = str(metadata.get("gateway_input_request_id") or "").strip()
        references = []
        if turn:
            path = self.storage.guidance_turn_index_path(turn, receipt.dedupe_key)
            raw, info = self.read(path, "conversation.ledger_retention.guidance_turn")
            expected = {"schema_version": "conversation_guidance_turn_ref.v1", "expected_turn_id": turn, "dedupe_key": receipt.dedupe_key}
            if info is not None:
                if raw != expected:
                    raise _Keep("guidance_index_unknown")
                references.append((path, info))
        if input_id:
            path = self.storage.guidance_input_index_path(input_id)
            raw, info = self.read(path, "conversation.ledger_retention.guidance_input")
            if info is not None:
                if raw is None or raw.get("schema_version") != "conversation_guidance_input_ref.v1":
                    raise _Keep("guidance_index_unknown")
                if raw.get("dedupe_key") == receipt.dedupe_key:
                    references.append((path, info))
        return turn, references

    # LLM: journal批必须已有purged证明；写门内仍核同一回执，turn锁先于receipt锁，引用先于权威回执。
    # 函数用途: 退休一个已清空回收站线程的已结算guidance侧记录。
    def guidance(self, name, thread_ids, verify):
        path = self.storage.guidance_dedupe_dir / name
        is_kept = kept_files.active_ref(path) is not None
        receipt, _ = self.guidance_record(path, thread_ids)
        if not verify(receipt):
            raise _Keep("journal_changed")
        turn, _ = self.guidance_references(receipt)
        if turn:
            digest = hashlib.sha256(turn.encode("utf-8")).hexdigest()
            for directory in (self.storage.guidance_submission_batches_dir, self.storage.guidance_ack_batches_dir):
                batch_dir = directory / digest
                if kept_files.active_dir(batch_dir) is not None:
                    if kept_files.listing(batch_dir, "*.json", page_size=1):
                        self.result["skipped"]["guidance_batches"] += 1
                elif self.info(batch_dir, directory=True) is not None:
                    self.result["skipped"]["guidance_batches"] += 1

        # LLM: 原精确回合锁保护同回合提交/确认；每次仅持一个receipt锁，读完所有索引后再逐个删。
        # 函数用途: 复读并按引用到权威的顺序执行guidance退休。
        def operation():
            from .store_guidance_ledger import GuidanceLedger

            ledger = GuidanceLedger(self.storage) if is_kept else None
            with ExitStack() as locks:
                if is_kept:
                    assert ledger is not None
                    if turn:
                        locks.enter_context(ledger.turn_guard(turn, blocking=False))
                    locks.enter_context(ledger.receipt_guard(path, blocking=False))
                else:
                    if turn:
                        turn_lock = self.storage.guidance_turn_index_dir / ("." + hashlib.sha256(turn.encode("utf-8")).hexdigest() + ".transition")
                        self.info(turn_lock)
                        locks.enter_context(locked_file_transition(turn_lock, blocking=False))
                    receipt_lock = path.with_name("." + path.name + ".transition")
                    self.info(receipt_lock)
                    locks.enter_context(locked_file_transition(receipt_lock, blocking=False))
                current, info = self.guidance_record(path, thread_ids)
                if current.to_dict() != receipt.to_dict():
                    raise _Keep("changed")
                _, references = self.guidance_references(current)
                if not verify(current):
                    raise _Keep("journal_changed")
                if is_kept:
                    from .observation_index import note_conv_db_mutation, resolve_conv_db_scope

                    kept_ref = kept_files.active_ref(path)
                    assert kept_ref is not None
                    resolved_scope = resolve_conv_db_scope(self.storage.root)
                    with kept_files.transaction(kept_ref.root, scope="user", durable=True, wait_ms=0) as conn:
                        for reference, reference_info in references:
                            self.unlink(reference, reference_info)
                        self.unlink(path, info)
                        if resolved_scope is not None:
                            conn.execute(
                                "DELETE FROM conversation_guidance_entries "
                                "WHERE conv_scope=? AND guidance_id=? AND status IN ('consumed', 'rejected')",
                                (resolved_scope[1], current.entry.guidance_id),
                            )
                            note_conv_db_mutation(*resolved_scope)
                    return "retired"
                for reference, reference_info in references:
                    self.unlink(reference, reference_info)
                self.unlink(path, info)
                if turn:
                    directory = self.storage.guidance_turn_index_path(turn, receipt.dedupe_key).parent
                    if self.info(directory, directory=True) is not None:
                        try:
                            directory.rmdir()
                        except OSError:
                            # best-effort: 原JSON锁伴生或同回合其他引用仍在时，保留目录供原清扫器处理。
                            pass
                return "retired"

        return self.run_write(operation)

    # LLM: JSON目录全扫后单独续扫原伴生锁；真正unlink仍由冻结try-flock/inode复核器执行，单片不收集整目录。
    # 函数用途: 有界回收一把移动归档留下的无数据老锁。
    def archive_lock(self, path):
        info = self.info(path)
        if info is None:
            raise _Keep("missing")
        if self.info(path.with_suffix("")) is not None:
            raise _Keep("lock_with_data")
        if info.st_mtime > self.now - 86400:
            return "not_due"

        # LLM: 原清扫器仍自行试锁并复核inode、年龄和data缺失；视窗只限制枚举，不替它决定删除。
        # 函数用途: 在一个写门中复用原单候选孤儿锁回收协议。
        def operation():
            latest = self.info(path)
            if latest is None:
                return "kept_missing"
            if _fingerprint(latest) != _fingerprint(info):
                raise _Keep("changed")
            window = _LockWindow(path, invalid_pattern="invalid_ledger_lock_window")
            count = cleanup_orphan_lock_files(window, now=self.now, data_sidecars_only=True)
            if count:
                self.result["deleted_items"] += count
                self.result["freed_bytes"] += latest.st_size
                return "retired"
            return "busy"

        return self.run_write(operation)


def _kept_directory_page(directory: Path, cursor: dict, limit: int) -> tuple[list[str], dict, bool]:
    after_leaf = cursor.get("kept_after", "") if isinstance(cursor, dict) and isinstance(cursor.get("kept_after"), str) else ""
    names, next_after, eof = kept_files.listing_page(directory, "*", after=after_leaf, limit=limit)
    next_scan = {"kept_after": next_after, "last_scanned": len(names)} if not eof and next_after else {"last_scanned": len(names)}
    return list(names), next_scan, eof


# LLM: 目录逐级no-follow复核，窗口只保留有限名称；不递归、不建立第二份索引。
# 函数用途: 读取续点之后的一片JSON名称。
def _window(scope, directory, cursor, limit):
    if kept_files.active_dir(directory) is not None:
        return _kept_directory_page(directory, cursor, limit)
    if scope.info(directory, directory=True) is None:
        return [], {}, True
    # The journal may already use half the receipt; keep room for the independent monitor page.
    options = {'checkpoint_bytes': 1024} if directory == scope.storage.guidance_dedupe_dir else {}
    return directory_page(scope.owner, directory.relative_to(scope.owner).parts, cursor, limit, require_dir_fd=False, **options)


# LLM: 原页API不附行offset且不限字节；先用no-follow FD限长探一行，再以原API按单行纯解析，批最多64行。
#   两次真实读取都计bytes，每行检查同一deadline；屏障、半行或超大行均不推进其水位，不做事后计量截断。
# 函数用途: 在原始字节与时间预算内构造一批正面退休证明。
def _journal_batch(home, cursor, result, limit, budget):
    offset = cursor["journal_offset"]
    path = Path(home.owner_data_dir) / "retention" / "retired_threads.jsonl"
    parts = path.relative_to(home.owner_home_dir).parts
    batch, proofs, examined, complete, deferred = {}, {}, 0, False, ""

    # 函数用途: 这一片的时间用完了没有；第一行还没核对完时不算，不然机器慢时台账永远不往前走。
    def out_of_time():
        return offset != cursor["journal_offset"] and budget.remaining_ms() <= 0

    try:
        descriptor = open_readonly_file_beneath(home.owner_home_dir, parts)
    except FileNotFoundError:
        return batch, offset, True, examined, proofs, deferred
    with os.fdopen(descriptor, "rb") as handle:
        handle.seek(offset)
        for _ in range(limit):
            available = budget.max_bytes - result["bytes"]
            if out_of_time() or available < 2:
                deferred = "budget"
                break
            before = os.fstat(handle.fileno())
            raw = handle.readline(available // 2 + 1)
            result["bytes"] += len(raw)
            if not raw:
                complete = True
                break
            if len(raw) > available // 2:
                if available == budget.max_bytes:
                    result["protected"]["journal_oversize"] += 1
                    complete = True
                else:
                    deferred = "budget"
                break
            if not raw.endswith(b"\n"):
                result["protected"]["journal_partial"] += 1
                complete = True
                break
            if out_of_time():
                deferred = "budget"
                break
            if _fingerprint(before) != _fingerprint(os.lstat(path)):
                result["protected"]["journal_changed"] += 1
                complete = True
                break
            page = iter_retired_threads(home, offset=offset, max_rows=1)
            result["bytes"] += max(0, page.next_offset - offset)
            examined += 1
            if page.next_offset - offset != len(raw):
                result["protected"]["journal_changed"] += 1
                complete = True
                break
            if not page.rows:
                offset = page.next_offset
                continue
            if out_of_time():
                deferred = "budget"
                break
            row = page.rows[0]
            state = retired_thread_state(home, row)
            if out_of_time():
                deferred = "budget"
                break
            if state in {"waiting", "unknown"}:
                result["protected"]["journal_" + state] += 1
                complete = True
                break
            if state == "purged":
                root = row["conversation_root"]
                candidate = {key: list(ids) for key, ids in batch.items()}
                candidate.setdefault(root, [])
                if row["thread_id"] not in candidate[root]:
                    candidate[root].append(row["thread_id"])
                if len(json.dumps(candidate).encode("utf-8")) > STORAGE_LANE_CURSOR_MAX_BYTES // 2:
                    result["protected"]["journal_cursor_window"] += 1
                    complete = not batch
                    break
                batch = candidate
                proofs[(root, row["thread_id"])] = row
            offset = page.next_offset
        else:
            complete = offset >= os.fstat(handle.fileno()).st_size
    return batch, offset, complete, examined, proofs, deferred


# LLM: 游标不是删除权；恢复的batch必须重读原journal并重新判定purged，不能只信持久化线程ID。
# 函数用途: 加载或复核本批正面退休证明。
def _prepare_batch(request, cursor, result, budget):
    active = bool(cursor.get("batch"))
    limit = LEDGER_GUIDANCE_JOURNAL_BATCH_ROWS if active else min(LEDGER_GUIDANCE_JOURNAL_BATCH_ROWS, budget.max_items - result["items"])
    batch, next_offset, complete, examined, proofs, deferred = _journal_batch(request.home, cursor, result, limit, budget)
    if active:
        original = cursor["batch"]
        batch = {root: [thread for thread in ids if thread in original.get(root, ())]
                 for root, ids in batch.items() if any(thread in original.get(root, ()) for thread in ids)}
        if batch != original:
            cursor.update(root=0, after="")
        next_offset = min(cursor["journal_next"], next_offset)
        complete = cursor["journal_complete"] if next_offset == cursor["journal_next"] else complete
    else:
        result["items"] += examined
    cursor.update(batch=batch, journal_next=next_offset, journal_complete=complete, journal_deferred=deferred)
    return proofs


# LLM: 外部游标仅提供续点，绝不能注入路径或删除证明；未知阶段从头扫，journal水位只认非负整数。
# 函数用途: 创建当前片的有界游标副本。
def _cursor(request):
    raw = request.cursor
    offset = raw.get("journal_offset", 0)
    offset = offset if type(offset) is int and 0 <= offset < (1 << 63) else 0
    try:
        valid_size = len(json.dumps(raw, allow_nan=False).encode("utf-8")) <= STORAGE_LANE_CURSOR_MAX_BYTES
    except (TypeError, ValueError, OverflowError, RecursionError):
        valid_size = False
    after = raw.get("after", "")
    if not valid_size or not isinstance(after, str) or len(after.encode("utf-8", errors="replace")) > 255:
        raw = {"journal_offset": offset}
    phase = raw.get("phase", "handled")
    phase = phase if phase in (*_PHASES, "guidance") else "handled"
    root = raw.get("root", 0)
    result = {"root": root if type(root) is int and 0 <= root < (1 << 63) else 0, "phase": phase,
              "after": raw.get("after", "") if isinstance(raw.get("after", ""), str) else "",
              "journal_offset": offset, "batch": {}}
    batch = raw.get("batch")
    next_offset = raw.get("journal_next", offset)
    if (phase == "guidance" and isinstance(batch, dict) and batch
            and all(isinstance(key, str) and isinstance(ids, list) and all(isinstance(value, str) for value in ids) for key, ids in batch.items())
            and type(next_offset) is int and offset <= next_offset < (1 << 63)):
        result.update(batch={key: list(ids) for key, ids in batch.items()}, journal_next=next_offset,
                      journal_complete=raw.get("journal_complete") is True,
                      journal_deferred=raw.get("journal_deferred") if raw.get("journal_deferred") in {"budget", "journal_partial"} else "")
    if phase in {"ledger_policies", "ledger_claims"} and raw.get("locks") is True:
        result["locks"] = True
    if len(json.dumps(result, allow_nan=False).encode("utf-8")) > STORAGE_LANE_CURSOR_MAX_BYTES:
        return {"root": 0, "phase": "handled", "after": "", "journal_offset": offset, "batch": {}}
    result['scan'] = deepcopy(raw.get('scan', {})) if isinstance(raw.get('scan', {}), dict) else {}
    return result


# LLM: 完整一轮后只保留journal确认水位；其他阶段回到起点，下轮才能重试busy或尚未到期记录。
# 函数用途: 标记全根阶段完成但不消费任何未知证明。
def _finish(result):
    result["complete"] = True
    result["cursor"] = {"root": 0, "phase": "handled", "after": "",
                        "journal_offset": result["cursor"]["journal_offset"], "batch": {}}
    return result


# LLM: 单个冻结请求入口；legal_hold零I/O零commit，单片封顶128条/8MiB/25ms，所有变更沿原写门和原锁。
# 函数用途: 逐根逐阶段清理会话侧账，并通过回执续扫退休证明。
def _maintain_ledger_retirement_page(request: StorageLaneRequest, *, roots: tuple, guidance: bool = False) -> dict:
    if request.legal_hold:
        return {"cursor": dict(request.cursor), "complete": True, "items": 0, "bytes": 0, "deferred_reason": "legal_hold"}
    cursor = _cursor(request)
    result = _receipt(cursor)
    if request.budget.exhausted():
        result["deferred_reason"] = "budget"
        return result
    budget = request.budget.capped(items=STORAGE_LANE_SLICE_ENTRIES, size=STORAGE_LANE_SLICE_BYTES, ms=STORAGE_LANE_SLICE_MS)
    owner = Path(request.home.owner_home_dir)
    scopes = {}
    proofs = {}

    # LLM: 构造只读布局，同片同根共用计量和预算；未知根路径不能逃出owner。
    # 函数用途: 取得一个当前片会话根的安全操作上下文。
    def scope_for(root):
        if root not in scopes:
            scopes[root] = _LedgerPass(ConversationStorage(root, initialize=False), request.now, request.run_write,
                owner=owner, receipt=result, budget=budget)
            if (
                (kept_files.active_dir(scopes[root].storage.guidance_dedupe_dir) is None
                 and kept_files.active_dir(scopes[root].storage.wake_handled_dir) is None)
                or os.path.lexists(root)
            ):
                scopes[root].info(root, directory=True)
        return scopes[root]

    while not budget.exhausted(result["items"], result["bytes"]):
        phase = cursor["phase"]
        if phase == "guidance":
            try:
                if not cursor["batch"] or not proofs:
                    proofs = _prepare_batch(request, cursor, result, budget)
                # 每片都要重新核对这批线程，核对本身可能就用完了时间；条目和字节还有余量就至少再办一条回执
                if replace(budget, deadline=None).exhausted(result["items"], result["bytes"]):
                    result["deferred_reason"] = "budget"
                    return result
                if not cursor["batch"]:
                    cursor["journal_offset"] = cursor.pop("journal_next")
                    if cursor.pop("journal_complete"):
                        return _finish(result)
                    deferred = cursor.pop("journal_deferred", "")
                    if deferred:
                        result["deferred_reason"] = deferred
                        return result
                    continue
                batch_roots = sorted(cursor["batch"])
                if cursor["root"] >= len(batch_roots):
                    cursor["journal_offset"] = cursor.pop("journal_next")
                    complete = cursor.pop("journal_complete")
                    deferred = cursor.pop("journal_deferred", "")
                    cursor.update(batch={}, root=0, after="")
                    if complete:
                        return _finish(result)
                    if deferred:
                        result["deferred_reason"] = deferred
                        return result
                    continue
                root_rel = batch_roots[cursor["root"]]
                root = owner / root_rel
                scope = scope_for(root)
                directory = scope.storage.guidance_dedupe_dir
                # LLM: 当前根只能消费当前批的purged线程集合，不以其他根同名线程授权。
                # 函数用途: 处理这一根的一条guidance回执。
                def operation(name):
                    # LLM: 原证明对象和当前trash/thread四态均须仍有效；不以一次批预读代替提交前授权。
                    # 函数用途: 在第一处unlink前再次核验当前线程仍已purged。
                    def verify(receipt):
                        row = proofs.get((root_rel, receipt.entry.target_id))
                        return row is not None and retired_thread_state(request.home, row) == "purged"

                    return scope.guidance(name, cursor["batch"][root_rel], verify)
            except (OSError, ValueError, _Keep) as error:
                result["protected"]["journal_unknown"] += 1
                if isinstance(error, OSError):
                    result["errors"].append({"code": "retired_journal_unreadable", "path": "data/retention/retired_threads.jsonl"})
                return _finish(result)
        else:
            if cursor["root"] >= len(roots):
                if not guidance:
                    return _finish(result)
                cursor.update(root=0, phase="guidance", after="", scan={})
                continue
            root = roots[cursor["root"]]
            try:
                scope = scope_for(root)
            except (OSError, ValueError, _Keep):
                result["protected"]["unsafe_root"] += 1
                cursor.update(root=cursor["root"] + 1, phase="handled", after="")
                continue
            directories = {"handled": scope.storage.wake_handled_dir,
                "ledger_policies": root / ".ledger_archive" / "policies",
                "ledger_claims": root / ".ledger_archive" / "claims",
                "quarantine_archive": scope.storage.wake_quarantine_archive_dir,
                "quarantine_unreadable": scope.storage.wake_quarantine_archive_dir / "unreadable"}
            directory = directories[phase]
            operation = (scope.handled if phase == "handled" else scope.quarantine if phase == "quarantine_archive"
                         else lambda name: scope.archive(directory / name))
        locking = phase in {"ledger_policies", "ledger_claims"} and cursor.get("locks") is True
        if locking:
            # LLM: JSON全扫之后按同一有限窗口续扫伴生锁，每把都走冻结回收器原协议。
            # 函数用途: 处理当前归档目录的一把老孤儿锁。
            def operation(name):
                return scope.archive_lock(directory / name)

        limit = min(STORAGE_LANE_SLICE_ENTRIES, budget.max_items - result["items"])
        if limit <= 0:
            break
        try:
            visited = 0
            # 删除会使目录偏移跳过相邻名字。沿用逐项续点，直到有一圈目录稳定。
            if (phase in {"ledger_policies", "ledger_claims", "quarantine_unreadable"} and not locking
                    and _supports_dir_fd() and kept_files.active_dir(directory) is None):
                def visit(fd, name):
                    if not name.endswith(".json"):
                        return False
                    try:
                        return scope.attempt(lambda path: scope.archive(path, fd), directory / name) == "retired"
                    # keep: 单件核验失败保留原件并记入回执，仍让本页其他归档得到处理。
                    except (OSError, ValueError):
                        scope.error("ledger_retirement_failed", directory / name)
                        return False

                seen, scan, directory_complete = directory_page(scope.owner, directory.relative_to(scope.owner).parts,
                    cursor.get('scan', {}), limit, visit=visit, deadline=budget.deadline)
                visited = scan.get("last_scanned", len(seen))
                names = []
            else:
                names, scan, directory_complete = _window(scope, directory, cursor.get('scan', {}), 1)
            scan.pop('last_scanned', None)
        except (OSError, ValueError, _Keep):
            result["protected"]["unsafe_directory"] += 1
            if phase == "guidance":
                scope.error("guidance_directory_unknown", directory)
                result["backlog"] += 1
                result["deferred_reason"] = "guidance_retry"
                return result
            result['deferred_reason'] = 'directory_unknown'
            return result
        for name in names:
            if scope.finished and budget.exhausted(result["items"], result["bytes"]):
                result["backlog"] += 1
                return result
            result["items"] += 1
            suffix = '.json.lock' if locking else '.json'
            if not name.endswith(suffix):
                cursor['scan'] = scan
                continue
            try:
                status = scope.attempt(operation, name)
                if phase == "guidance" and status in {"busy", "kept_journal_changed"}:
                    result["backlog"] += 1
                    result["deferred_reason"] = "guidance_retry"
                    return result
            except _SliceEnd:
                result["backlog"] += 1
                return result
            except WakeLocatorUnconfirmed:
                result["protected"]["wake_locator_unconfirmed"] += 1
                # scan 是实际目录续点，after 只记录上次看到的名字。先让下一片重试原件；
                # 同一件连续不确定则只推进枚举，保留原件到下轮，不饿死别的回执。
                if cursor["after"] != name:
                    cursor["after"] = name
                    result["backlog"] += 1
                    result["deferred_reason"] = "wake_locator_unconfirmed"
                    return result
            except (OSError, ValueError, DataCorruptionError):
                scope.error("ledger_retirement_failed", directory / name)
                if phase == "guidance":
                    result["backlog"] += 1
                    result["deferred_reason"] = "guidance_retry"
                    return result
            cursor["after"] = name
            cursor['scan'] = scan
        if not names:
            result['items'] += max(1, visited)
            cursor['scan'] = scan
        if directory_complete:
            cursor['scan'] = {}
            if phase in {"ledger_policies", "ledger_claims"} and not locking:
                cursor.update(locks=True, after="", scan={})
                continue
            cursor.pop("locks", None)
            cursor["after"] = ""
            if phase == "guidance":
                cursor["root"] += 1
            else:
                next_phase = _PHASES.index(phase) + 1
                if next_phase == len(_PHASES):
                    cursor.update(root=cursor["root"] + 1, phase="handled")
                else:
                    cursor["phase"] = _PHASES[next_phase]
    result["deferred_reason"] = "budget"
    return result


def _monitor_leaf(name):
    return (isinstance(name, str) and name not in ('', '.', '..') and len(os.fsencode(name)) <= 255
            and not any(ch in name for ch in ('/', '\\', '\x00')))


def _monitor_pair(scope, path, since, *, recovering=False):
    """Derive authority from the original records, never from the resume token."""
    signal, info, due = scope.handled_record(path)
    if not due:
        raise _Keep('monitor_not_due')
    if (not _timestamp(signal.created_at) or signal.created_at < since or signal.handled_at < since
            or signal.reason != 'scheduled_job_due' or not signal.dedupe_key):
        raise _Keep('monitor_outside_generation')
    if recovering:  # All checks below run under the same publication and leaf guards as the unlink.
        if any(scope.entry_info(location / path.name) for location in (scope.storage.wake_queue_dir / 'urgent',
                scope.storage.wake_queue_dir / 'normal', scope.storage.wake_quarantine_dir,
                scope.storage.wake_quarantine_archive_dir)):
            raise _Keep('monitor_other_canonical')
        if (not has_task_responsibility_index(scope.storage)
                or not settled_monitor_roots_unreferenced(scope.storage, signal,
                                                          should_yield=scope.out_of_time)):
            if scope.out_of_time():
                raise _SliceEnd
            raise _Keep('monitor_referenced_or_index_unknown')
    dedupe = scope.storage.wake_dedupe_path(signal.thread_id, signal.dedupe_key)
    try:
        match, di = scope.dedupe_candidate(signal, published_only=True)  # Original frozen identity and retain_handled.
    except _SliceEnd:
        if not scope.out_of_time():
            other = scope.entry_info(dedupe)
            if other is not None and info.st_size + other.st_size > scope.budget.max_bytes:
                raise _Keep('monitor_item_exceeds_budget') from None
        raise
    if match != dedupe and not (recovering and scope.entry_info(dedupe) is None):
        raise _Keep('monitor_not_paired')
    return signal, info, dedupe, di


def _monitor_mark(info):
    if info is None:
        return None
    if isinstance(info, kept_files.KeptStat):
        return [0, int(info.revision), int(info.st_size), int(info.st_mtime_ns), int(info.st_mtime_ns)]
    return list(_fingerprint(info))


def _monitor_select(scope, path, since):
    current = scope.entry_info(path)
    if current is None or current.st_mtime > scope.now - HANDLED_WAKE_RETENTION_DAYS * 86400:
        raise _Keep('monitor_not_due')  # New writes cannot become eligible through this extra pass early.
    if current.st_size > scope.budget.max_bytes:
        raise _Keep('monitor_item_exceeds_budget')
    _, hi, dedupe, di = _monitor_pair(scope, path, since)
    if hi.st_size + di.st_size > scope.budget.max_bytes:
        raise _Keep('monitor_item_exceeds_budget')
    locks = []
    for body in (path, dedupe):
        if kept_files.active_ref(body) is not None:
            li = scope.info(body.with_name(body.name + '.lock'))
            if li is not None and (li.st_size or scope.now - li.st_mtime < _ORPHAN_LOCK_MIN_AGE_SECONDS):
                raise _Keep('monitor_lock_not_ready')
            locks.append(_monitor_mark(li) if li is not None else [0, 0, 0, 0, 0])
            continue
        li = scope.info(body.with_name(body.name + '.lock'))
        if li is None or li.st_size or scope.now - li.st_mtime < _ORPHAN_LOCK_MIN_AGE_SECONDS:
            raise _Keep('monitor_lock_not_ready')
        locks.append(_monitor_mark(li))
    # Record existing identities BEFORE attempting a mutation (published by the caller).
    return [path.name, dedupe.name, _monitor_mark(hi), _monitor_mark(di), *locks]


def _monitor_apply(scope, job, since):
    """Recheck every live byte's proof under the original gates; a crash replays this same pair."""
    if (not isinstance(job, list) or len(job) != 6 or not all(_monitor_leaf(n) and n.endswith('.json') for n in job[:2])
            or not all(isinstance(stamp, list) and len(stamp) == 5 and all(type(i) is int for i in stamp)
                       for stamp in job[2:])):
        raise _Keep('monitor_invalid_position')
    paths = (scope.storage.wake_handled_dir / job[0], scope.storage.wake_dedupe_dir / job[1])
    if job[2][2] + job[3][2] > scope.budget.max_bytes:
        raise _Keep('monitor_item_exceeds_budget')

    kept_ref = kept_files.active_ref(paths[0])
    if kept_ref is not None:
        def write_kept():
            before = [scope.entry_info(paths[0]), scope.entry_info(paths[1])]
            if any(info is not None and _monitor_mark(info) != job[2 + i] for i, info in enumerate(before)):
                raise _Keep('changed')
            if before[0] is None and before[1] is not None:
                raise _Keep('monitor_not_paired')
            if before[0] is not None:
                if not has_task_responsibility_index(scope.storage):
                    raise _Keep('monitor_publication_guard_missing')
                with ordinary_wake_responsibility_guard(scope.storage, blocking=False), ExitStack() as locks:
                    for i in (1, 0):
                        li = scope.info(paths[i].with_name(paths[i].name + '.lock'))
                        if job[4 + i] != [0, 0, 0, 0, 0]:
                            if i == 1 and li is None and before[1] is None:
                                pass
                            elif li is None or _monitor_mark(li) != job[4 + i] or scope.now - li.st_mtime < _ORPHAN_LOCK_MIN_AGE_SECONDS:
                                raise _Keep('changed')
                        elif li is not None and (li.st_size or scope.now - li.st_mtime < _ORPHAN_LOCK_MIN_AGE_SECONDS):
                            raise _Keep('changed')
                        if i == 1 and before[1] is None:
                            continue
                        locks.enter_context(locked_file_transition(paths[i], blocking=False))
                    with kept_files.transaction(kept_ref.root, scope=kept_ref.family.scope, durable=True, wait_ms=0):
                        _, hi, derived, di = _monitor_pair(scope, paths[0], since, recovering=True)
                        if (derived != paths[1] or _monitor_mark(hi) != job[2]
                                or (di is not None and _monitor_mark(di) != job[3])):
                            raise _Keep('changed')
                        if di is not None:
                            scope.unlink(paths[1], di)
                        scope.unlink(paths[0], hi)
            for i, path in enumerate(paths):
                lock_candidate = path.with_name(path.name + '.lock')
                if not os.path.lexists(lock_candidate) or scope.entry_info(path) is not None:
                    continue
                fd = open_directory_beneath(scope.owner, path.parent.relative_to(scope.owner).parts, require_dir_fd=True)
                try:
                    if _cleanup_orphan_lock_at(
                        fd,
                        path.name + '.lock',
                        current=scope.now,
                        confirm=lambda st, i=i: (job[4 + i] == [0, 0, 0, 0, 0] or _monitor_mark(st) == job[4 + i]) and st.st_size == 0,
                        data_exists=lambda p=path: scope.entry_info(p) is not None,
                    ):
                        scope.result['deleted_items'] += 1
                finally:
                    os.close(fd)
            return 'retired'
        return scope.run_write(write_kept)

    def write():
        with ExitStack() as dirs:
            fds = []
            for path in paths:
                fd = open_directory_beneath(scope.owner, path.parent.relative_to(scope.owner).parts, require_dir_fd=True)
                dirs.callback(os.close, fd)
                fds.append(fd)
            def seen(i, *, lock=False):
                try:
                    return os.stat(paths[i].name + ('.lock' if lock else ''), dir_fd=fds[i], follow_symlinks=False)
                # absent: 这一份（或它的锁）已不在；调用处按“已删”核对 job 里记下的身份，不当成读错
                except FileNotFoundError:
                    return None

            before = [seen(0), seen(1)]
            if any(info is not None and _monitor_mark(info) != job[2+i] for i, info in enumerate(before)):
                raise _Keep('changed')
            if before[0] is None and before[1] is not None:
                raise _Keep('monitor_not_paired')  # Never remove a dedupe record without live handled proof.
            if before[0] is not None:
                if scope.info(scope.storage.wake_task_index_lock_path) is None:
                    raise _Keep('monitor_publication_guard_missing')
                # This branch admits only scheduled_job_due; re-read it under the ordinary publisher's
                # own guard. No data may change unless that positive type and frozen generation still match.
                dirs.enter_context(ordinary_wake_responsibility_guard(scope.storage, blocking=False))
                with ExitStack() as locks:
                    for i in (1, 0):  # publication/resp -> dedupe -> handled, no lock creation
                        li = seen(i, lock=True)
                        if i == 1 and li is None and before[1] is None:
                            continue  # last cursor survived after dedupe/lock already went away
                        if li is None or _monitor_mark(li) != job[4+i] or scope.now - li.st_mtime < _ORPHAN_LOCK_MIN_AGE_SECONDS:
                            raise _Keep('changed')
                        if not locks.enter_context(try_existing_file_transition_at(fds[i], paths[i])):
                            raise BlockingIOError
                    _, hi, derived, di = _monitor_pair(scope, paths[0], since, recovering=True)
                    if (derived != paths[1] or _monitor_mark(hi) != job[2]
                            or (di is not None and _monitor_mark(di) != job[3])):
                        raise _Keep('changed')  # Verify BOTH generations before the first unlink.
                    for i, info in ((1, di), (0, hi)):
                        if info is None:
                            continue
                        latest = os.stat(paths[i].name, dir_fd=fds[i], follow_symlinks=False)
                        if (latest.st_nlink != 1 or _monitor_mark(latest) != job[2+i]
                                or _fingerprint(latest) != _fingerprint(info)):
                            raise _Keep('changed')
                        os.unlink(paths[i].name, dir_fd=fds[i])
                        scope.result['deleted_items'] += 1
                        scope.result['freed_bytes'] += latest.st_size
            # Neither the cursor nor a vanished body authorizes unlocking. Original FD-based
            # proof requires an absent companion, >=24h, same single-link inode and successful try-flock.
            for i, path in enumerate(paths):
                if _cleanup_orphan_lock_at(fds[i], path.name + '.lock', current=scope.now,
                                           confirm=lambda st, i=i: _monitor_mark(st) == job[4+i] and st.st_size == 0):
                    scope.result['deleted_items'] += 1
            return 'retired'
    return scope.run_write(write)


def _monitor_page(request, state, result, budget):
    """One bounded owner-wide stream. A completed sweep sleeps a day; main GC keeps its own position."""
    walk = state.get('monitor_retire')
    if not isinstance(walk, dict) or not _timestamp(walk.get('since')) or not _timestamp(walk.get('due')):
        if _timestamp(request.now):
            # First observation is not an assertion about the installed version or the age of old data.
            state['monitor_retire'] = {'since': request.now, 'due': request.now + HANDLED_WAKE_RETENTION_DAYS * 86400}
        return
    if request.now < walk['due']:
        return
    if budget.max_items == 1:
        walk['yield_one'] = not walk.get('yield_one', False)
        if not walk['yield_one']:
            return
    cap = min(32, max(1, budget.max_items // 2))
    # Keep at least half the time for the pre-existing ledger work and publication of both cursors.
    window = budget.remaining_ms()
    page = replace(budget, max_items=cap, deadline=time.monotonic() + min(7.0, window * 0.35) / 1000)
    owner = Path(request.home.owner_home_dir)
    stores = Path(request.home.owner_workspace_dir).relative_to(owner).parts + ('runtime', 'workspaces')
    phase = walk.get('phase', 'direct')
    if phase not in ('direct', 'roots', 'workspace'):
        raise ValueError('invalid_monitor_root_position')
    if phase == 'roots':
        try:
            names, scan, eof = directory_page(owner, stores, walk.get('roots', {}), 1,
                                              require_dir_fd=False, checkpoint_bytes=1024, deadline=page.deadline)
        except (OSError, ValueError):
            result['items'] += 1
            result['protected']['monitor_unknown_roots'] += 1
            walk.pop('roots', None)  # Restart discovery only; do not block the ordinary GC.
            return
        result['items'] += max(1, scan.pop('last_scanned', len(names)))
        walk['roots'] = scan
        if not names:
            if eof:
                elapsed_days = int((request.now - walk['due']) // 86400)
                state['monitor_retire'] = {'since': walk['since'], 'due': walk['due'] + (elapsed_days + 1) * 86400}
            return
        walk.update(phase='workspace', workspace=names[0])
        phase = 'workspace'
    if phase == 'workspace' and not _monitor_leaf(walk.get('workspace')):
        raise ValueError('invalid_monitor_workspace')
    parts = ('conversations',) if phase == 'direct' else (*stores, walk['workspace'], 'conversations')
    if page.exhausted(result['items'], result['bytes']):
        return
    try:
        scope = _LedgerPass(ConversationStorage(owner.joinpath(*parts), initialize=False), request.now,
                            request.run_write, owner=owner, receipt=result, budget=budget)
        if kept_files.active_dir(scope.storage.wake_handled_dir) is None or os.path.lexists(scope.root):
            scope.info(scope.root, directory=True)
    except (OSError, ValueError, _Keep):
        walk.update(phase='roots')
        for key in ('workspace', 'scan', 'pending'):
            walk.pop(key, None)
        return
    pending = walk.setdefault('pending', [])
    # Only process marks from a previous receipt. Never issue an unlink on the selecting visit.
    while pending and not (scope.finished and page.exhausted(result['items'], result['bytes'])):
        result['items'] += 1
        try:
            # The soft per-stage window admits work; an in-flight proof uses the unchanged
            # parent hard deadline. Restarting that proof at every soft cutoff can starve deep roots.
            scope.attempt(lambda job: _monitor_apply(scope, job, walk['since']), pending[0])
        # keep: monitor_slice_end 计入 skipped；本片预算在证明中途用完，pending[0] 原样留到下一片重放
        except _SliceEnd:
            result['skipped']['monitor_slice_end'] += 1
            return
        # keep: monitor_pair_retry 记入本通道 errors；已持久的这一对原样留着，下一片重放（可能已删一半）
        except (OSError, ValueError, DataCorruptionError):
            scope.error('monitor_pair_retry', scope.storage.wake_handled_dir)
            return
        pending.pop(0)
    if pending:
        return
    # All marks share this single root, so their arrays require no per-record path or extra file.
    while not (scope.finished and page.exhausted(result['items'], result['bytes'])):
        try:
            if kept_files.active_dir(scope.storage.wake_handled_dir) is not None:
                names, scan, eof = _kept_directory_page(scope.storage.wake_handled_dir, walk.get('scan', {}), 1)
            else:
                names, scan, eof = directory_page(owner, (*parts, 'wake_queue', 'handled'), walk.get('scan', {}),
                                                  1, require_dir_fd=False, checkpoint_bytes=1024, deadline=page.deadline)
        except (OSError, ValueError):
            result['items'] += 1
            result['protected']['monitor_unknown_directory'] += 1
            if not pending:
                walk.update(phase='roots')
                for key in ('workspace', 'scan', 'pending'):
                    walk.pop(key, None)
            break
        result['items'] += max(1, scan.pop('last_scanned', len(names)))
        if names and names[0].endswith('.json'):
            path = scope.storage.wake_handled_dir / names[0]
            try:
                mark = _monitor_select(scope, path, walk['since'])
                if len(json.dumps([*pending, mark], separators=(',', ':'))) > 1536:
                    break  # Do not skip the first mark of the next bounded batch.
                pending.append(mark)
            # keep: monitor_slice_end 计入 skipped；本批停在这个名字前，下一片从它开始
            except _SliceEnd:
                result['skipped']['monitor_slice_end'] += 1
                break
            except _Keep as exc:
                if str(exc) != 'monitor_not_due':
                    result['protected'][str(exc)] += 1
            # keep: monitor_pair_unreadable 记入本通道 errors；这一对原件不动，下一轮再看
            except (OSError, ValueError, DataCorruptionError):
                scope.error('monitor_pair_unreadable', path)
        scope.finished = True
        walk['scan'] = scan
        if eof:
            if not pending:
                walk.update(phase='roots')
                for key in ('workspace', 'scan', 'pending'):
                    walk.pop(key, None)
            break


def maintain_conversation_ledgers_lane(request: StorageLaneRequest) -> dict:
    """规范根、原退休阶段和初始GC共用持久lane续点与一份预算。"""
    if request.legal_hold:
        return {"cursor": dict(request.cursor), "complete": True, "items": 0, "bytes": 0,
                "deferred_reason": "legal_hold"}
    from .store import ConversationStore

    raw = request.cursor
    state = deepcopy(raw) if raw.get('version') == 2 else {
        'version': 2, 'discovery': 'direct', 'stage': 'retire', 'inner': deepcopy(raw),
        'journal_offset': raw.get('journal_offset', 0),
    }
    result = _receipt(state)
    if request.budget.exhausted():
        result['deferred_reason'] = 'budget'
        return result
    inner = state.get('inner')
    stock = (state.get('stage') == 'gc' and isinstance(inner, dict) and inner.get('phase') == 'locks'
             and inner.get('turn_stock') is True)
    budget = request.budget.capped(items=128, size=8 * 1024 * 1024, ms=STORAGE_LANE_SLICE_MS if stock else 25)
    should_yield = None
    if stock:
        # 只借本户现有墙钟额度；给在途单件及原游标提交留 5ms，额外工作在 35ms
        # 本线程 CPU 处停收下一件，不把宿主其他线程的负载计入。单次系统调用不可抢占。
        budget = replace(budget, deadline=budget.deadline - _TURN_STOCK_FINISH_RESERVE_MS / 1000)
        cpu_end = time.thread_time() + _TURN_STOCK_CPU_MS / 1000

        def stock_cpu_exhausted():
            return time.thread_time() >= cpu_end

        should_yield = stock_cpu_exhausted
    owner = Path(request.home.owner_home_dir)
    workspace_parts = Path(request.home.owner_workspace_dir).relative_to(owner).parts + ('runtime', 'workspaces')
    _monitor_page(request, state, result, budget)
    if result['items'] and not stock:
        # Part of this tick was used by a due revisit; leave the usual finish reserve before
        # admitting more primary work. Do not reduce the normal idle or long GC stock tick.
        budget = replace(budget, deadline=budget.deadline - _TURN_STOCK_FINISH_RESERVE_MS / 1000)
    if state.get('ledger_waiting_monitor') is True:
        if state['monitor_retire']['due'] > request.now:
            state.pop('ledger_waiting_monitor')
            result['complete'] = True
        return result
    while (not budget.exhausted(result['items'], result['bytes'])
           and (should_yield is None or not should_yield())):
        discovery = state.get('discovery', 'direct')
        if discovery not in {'direct', 'workspaces', 'guidance'}:
            raise ValueError('invalid_ledger_root_cursor')
        if discovery == 'workspaces' and not state.get('workspace'):
            names, scan, complete = directory_page(owner, workspace_parts, state.get('roots', {}), 1,
                                                   require_dir_fd=False, checkpoint_bytes=1024)
            state['roots'] = scan
            result['items'] += max(1, scan.pop('last_scanned', len(names)))
            if not names:
                if complete:
                    state.update(discovery='guidance', inner={'phase': 'guidance', 'journal_offset': state.get('journal_offset', 0)})
                    for key in ('roots', 'workspace', 'stage'):
                        state.pop(key, None)
                continue
            state['workspace'] = names[0]
            if budget.exhausted(result['items'], result['bytes']):
                break
        name = state.get('workspace', '')
        if discovery == 'workspaces' and (not isinstance(name, str) or name in {'', '.', '..'}
                or any(part in name for part in ('/', '\\', '\x00'))):
            raise ValueError('invalid_ledger_workspace')
        parts = ('conversations',) if discovery == 'direct' else (*workspace_parts, name, 'conversations')
        root = owner.joinpath(*parts)
        remaining = budget.max_items - result['items']
        child = replace(request, cursor=state.get('inner', {}),
                        budget=replace(budget, max_items=remaining, max_bytes=budget.max_bytes - result['bytes']))
        if discovery == 'guidance' or state.get('stage', 'retire') == 'retire':
            report = _maintain_ledger_retirement_page(child, roots=() if discovery == 'guidance' else (root,),
                                                     guidance=discovery == 'guidance')
        else:
            # 创建只读布局，只有实际精确候选动作进入既有协调写门。
            store = ConversationStore(root, initialize=False)
            report = store.gc_stale_ledger_records(now=request.now, cursor=child.cursor,
                       max_items=remaining, deadline=budget.deadline,
                       run_write=None if type(request) is StorageLaneRequest and request.commit is None else request.run_write,
                       max_bytes=budget.max_bytes - result['bytes'], owner_root=owner, should_yield=should_yield)
        result['items'] += report['items']
        result['bytes'] += report.get('bytes', 0)
        for key in ('deleted_items', 'freed_bytes'):
            result[key] += report.get(key, 0)
        # 原GC报告的是实际unlink数；不能让owner回执把清掉的锁记成零。
        result['deleted_items'] += report.get('cleaned_orphan_locks', 0) + report.get('settled_thread_files', 0)
        for key in ('protected', 'skipped'):
            result[key].update(report.get(key, {}))
        result['errors'].extend(report.get('errors', [])[:max(0, 16 - len(result['errors']))])
        state['inner'] = report['cursor']
        if discovery == 'guidance':
            state['journal_offset'] = report['cursor'].get('journal_offset', state.get('journal_offset', 0))
        if not report['complete'] and not report.get('scan_complete'):
            result['deferred_reason'] = report.get('deferred_reason', 'budget')
            return result
        if not report['complete']:
            state['unknown_seen'] = True
        if discovery == 'guidance':
            result['complete'] = not state.get('unknown_seen', False)
            result['cursor'] = {'version': 2, 'discovery': 'direct', 'stage': 'retire',
                                'journal_offset': state.get('journal_offset', 0)}
            if 'monitor_retire' in state:
                result['cursor']['monitor_retire'] = state['monitor_retire']
                if result['complete'] and state['monitor_retire']['due'] <= request.now:
                    result['cursor']['ledger_waiting_monitor'] = True
                    result['complete'] = False
            return result
        if state.get('stage', 'retire') == 'retire':
            state.update(stage='gc', inner={})
        else:
            state.update(discovery='workspaces', stage='retire', inner={})
            state.pop('workspace', None)
    result['deferred_reason'] = 'budget'
    return result
