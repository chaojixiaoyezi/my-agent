# LLM: 维护回执与队列、索引投影；读取可能执行显式迁移，修改须核对幂等及崩溃恢复测试。
# 模块用途: 维护唯一guidance回执及可修复投影；显式资源选项沿原锁到底，None保持旧行为。
from __future__ import annotations

import hashlib
import json
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

from ..common.json_io import (
    check_io_deadline,
    write_private_json_file_atomic_no_newline_unlocked,
    write_private_text_file_atomic_unlocked,
)
from ..contracts.optimization_contracts import require_schema_generation
from ..gateway_parts.io import (
    locked_file_transition,
    read_json_file_report,
    write_json_file_atomic,
)
from ..runtime_errors import DataCorruptionError
from .guidance_pending_index import GuidancePendingIndex
from .models import GuidanceEntry
from .observation_index import (
    conversation_write_wait_ms,
    guidance_table_marker,
    is_conv_table_marked,
    note_conv_db_mutation,
    query_conv_turn_flags,
    resolve_conv_db_scope,
)
from .store_guidance_records import (
    GuidanceOnceReceipt,
    _guidance_rebound_from_turn_ids,
    _legacy_prompt_submission_unknown_receipt,
)
from .store_io import unlink_quietly
from .store_layout import ConversationStorage

_KEPT_FILES_MOD = None


def _kept_files():
    global _KEPT_FILES_MOD
    if _KEPT_FILES_MOD is None:
        from ..user_space import kept_files as mod
        _KEPT_FILES_MOD = mod
    return _KEPT_FILES_MOD


def path_exists_kept_or_file(path: Path) -> bool:
    kept = _kept_files()
    if kept.active_ref(path) is not None:
        return kept.exists(path)
    return path.exists()


def remove_kept_or_file(path: Path) -> None:
    kept = _kept_files()
    ref = kept.active_ref(path)
    if ref is not None:
        kept.remove(path, missing_ok=True)
        resolved = resolve_conv_db_scope(
            path.parent.parent
            if path.parent.parent.name in ("guidance_turn_index", "guidance_submission_batches", "guidance_ack_batches")
            else path.parent
        )
        if resolved is None and len(path.parents) > 2:
            resolved = resolve_conv_db_scope(path.parents[2])
        if resolved is not None:
            note_conv_db_mutation(*resolved)
        return
    unlink_quietly(path)


def note_storage_guidance_mutation(storage: ConversationStorage) -> None:
    resolved = resolve_conv_db_scope(storage.root)
    if resolved is not None:
        note_conv_db_mutation(*resolved)


def storage_has_turn_or_batch_rows(storage: ConversationStorage) -> bool:
    resolved = resolve_conv_db_scope(storage.root)
    if resolved is None:
        return True
    owner_root, conv_scope = resolved
    if not is_conv_table_marked(owner_root, guidance_table_marker(conv_scope)):
        if not _kept_files().is_writable_process():
            return True
        GuidanceLedger(storage).pending_index().ensure_db_active()
    return query_conv_turn_flags(owner_root, conv_scope, storage=storage).has_guidance_turn_or_batches


def list_kept_or_dir_json_paths(directory: Path) -> list[Path]:
    kept = _kept_files()
    if kept.active_dir(directory) is not None:
        return [directory / name for name in kept.listing(directory, "*.json")]
    if not directory.is_dir():
        return []
    return sorted(directory.glob("*.json"))


# LLM: 维护回执与队列、索引投影；读取可能执行显式迁移，修改须核对幂等及崩溃恢复测试。
# 类用途: 维护原guidance账；try-lock和纯deadline不授写权、不改变幂等或迁移顺序。
class GuidanceLedger:
    # LLM: 只绑定唯一存储上下文；初始化不读写回执、迁移数据或创建新锁。
    # 函数用途: 为插话事务提供同源路径、回执读取及可修复投影。
    def __init__(self, storage: ConversationStorage) -> None:
        self.storage = storage
        self._pending = GuidancePendingIndex(storage, self)

    # LLM: 所有调用共用同源投影；构造不打开SQLite，不改变原锁序。
    # 函数用途: 返回可重建的插话定位器。
    def pending_index(self) -> GuidancePendingIndex:
        return self._pending

    @contextmanager
    def _db_record_write(self, ref, path, payload, options):
        # 978：原 JSON 写者先取得叶子锁；到其实际写入点才借个人库，并按剩余时间等。
        with ExitStack() as transaction:
            def begin_at_write(stage):
                if stage == "write":
                    transaction.enter_context(_kept_files().transaction(
                        ref.root, scope="user", durable=True,
                        wait_ms=conversation_write_wait_ms(options.get("blocking", True), options.get("deadline")),
                    ))
            write_json_file_atomic(path, payload, write_stage=begin_at_write, **options)
            yield

    # LLM: 调用方仍持原receipt锁；意图仅定位恢复，canonical先提交，投影失败不能回滚事实。
    # 函数用途: 原子发布规范回执并在同一原锁内维护pending投影。
    def write_receipt(self, path, payload, *, writer=None, blocking=True, deadline=None):
        options = {} if blocking and deadline is None else {"blocking": blocking, **({} if deadline is None else {"deadline": deadline})}
        kept = _kept_files()
        self._pending.ensure_db_active(blocking=blocking, deadline=deadline)
        ref = kept.active_ref(path)
        if ref is not None and (writer is None or writer is write_json_file_atomic):
            check_io_deadline(deadline)
            with self._db_record_write(ref, path, payload, options):
                self.repair_projections(GuidanceOnceReceipt.from_dict(payload), **options)
            note_storage_guidance_mutation(self.storage)
            return
        marker = self._pending.dirty_path(path)
        check_io_deadline(deadline)
        write_private_text_file_atomic_unlocked(marker, json.dumps({"receipt": str(path)}), replace_once=True)
        check_io_deadline(deadline)
        (writer or write_json_file_atomic)(path, payload, **options)
        self.repair_projections(GuidanceOnceReceipt.from_dict(payload), **options)
        check_io_deadline(deadline)
        marker.unlink(missing_ok=True)

    def write_batch(self, path, batch, *, writer):
        # 原个人库批次是 durable=True；拆开投影后，权威批次仍须自己提交落稳再返回。
        options = {"durability": "state"} if _kept_files().active_ref(path) is not None else {}
        writer(path, batch, **options)
        note_storage_guidance_mutation(self.storage)

    # LLM: 精确ID查独立退休日志投影，旧map未迁移时缺失不能当未送达。
    # 函数用途: 取得一条消息的送达时间。
    def delivered_at(self, guidance_id, *, blocking=True, deadline=None):
        return self._pending.delivered(guidance_id, blocking=blocking, deadline=deadline)

    # 函数用途: 为单条 guidance 回执提供进程内有序锁与数据库乐观版本作用域，登记类启用时不落伴生锁文件。
    @contextmanager
    def receipt_guard(self, receipt_path: Path, *, blocking: bool = True, deadline: float | None = None):
        # 通用 active_ref 也会触发首次搬家；先走本域旧件冲突规则，不让直接查询先收掉另一份。
        self._pending.ensure_db_active(blocking=blocking, deadline=deadline)
        check_io_deadline(deadline)
        kept = _kept_files()
        if kept.active_ref(receipt_path) is not None:
            lock_key = receipt_path.with_name(f"__transition_{receipt_path.name}")
            with locked_file_transition(lock_key, blocking=blocking), kept.locked_path_scope(receipt_path):
                yield
            return
        transition = receipt_path.with_name(f".{receipt_path.name}.transition")
        lock_options = {} if blocking else {"blocking": False}
        with locked_file_transition(transition, **lock_options):
            yield

    # LLM: GuidanceLedger：运行循环与终态结算共用精确回合锁；不得改变与 Gateway 外锁、回执锁的获取顺序。
    # 函数用途: 返回一个精确活动回合的补充消息状态转换锁。
    def turn_guard(self, expected_turn_id: str, *, blocking: bool = True):
        turn_id = str(expected_turn_id or "").strip()
        if not turn_id:
            raise ValueError("guidance turn transition requires expected_turn_id")
        self._pending.ensure_db_active(blocking=blocking)
        digest = hashlib.sha256(turn_id.encode("utf-8")).hexdigest()
        kept = _kept_files()
        turn_probe = self.storage.guidance_turn_index_dir / digest / "__turn_transition.json"
        if kept.active_ref(turn_probe) is not None:
            return locked_file_transition(turn_probe, blocking=blocking)
        return locked_file_transition(
            self.storage.guidance_turn_index_dir / f".{digest}.transition", blocking=blocking
        )

    # LLM: GuidanceLedger：调用方已持有回执锁；坏账与缺失分开，旧版迁移会写回，不得把旧送达标记当成模型确认。
    # 函数用途: 在已持有 transition lock 时读取校验回执，并封存旧版已送达但未结算的模糊状态。
    # LLM: 原默认blocking=True/deadline=None保持；短窗显式False贯通原JSON/JSONL锁，拿锁/读后/下一副作用前核同一预算，不将busy视为空。
    # 函数用途: 维持该原账本步骤；到期保已提交事实并让原调用方门外处理，不回滚或重放模型。
    def read_receipt(self, path: Path, *, blocking: bool = True, deadline: float | None = None) -> GuidanceOnceReceipt | None:
        check_io_deadline(deadline)
        options = {} if blocking and deadline is None else {"blocking": blocking, **({} if deadline is None else {"deadline": deadline})}
        report = read_json_file_report(path, context="conversation.guidance_once.read", **options)
        check_io_deadline(deadline)
        if not blocking and report.lock_busy:
            raise BlockingIOError("guidance original JSON lock is busy")
        if report.load_error is not None:
            raise DataCorruptionError(f"conversation guidance receipt is unreadable: {path.name}")
        if not report.payload:
            if path_exists_kept_or_file(path):
                raise DataCorruptionError(
                    f"conversation guidance receipt is empty or invalid: {path.name}"
                )
            return None
        receipt = GuidanceOnceReceipt.from_dict(report.payload)
        if report.payload.get("schema_version") != "conversation_guidance_once.v4":
            self.write_receipt(path, receipt.to_dict(), **options)
        delivered_at = float(
            self.delivered_at(receipt.entry.guidance_id, **options)
        )
        if delivered_at > 0 and receipt.status in {"pending", "reserved"}:
            metadata = receipt.entry.metadata if isinstance(receipt.entry.metadata, dict) else {}
            receipt = _legacy_prompt_submission_unknown_receipt(
                receipt,
                old_turn_id=str(metadata.get("expected_turn_id") or "").strip(),
                delivered_at=delivered_at,
            )
            self.write_receipt(path, receipt.to_dict(), **options)
        check_io_deadline(deadline)
        return receipt

    # LLM: GuidanceLedger：回执是权威；先修新回合、输入引用及队列，最后清旧引用，保证半写入后仍可发现。
    # 函数用途: 一次性修复补充消息的队列和索引投影，收口恢复改绑过程中的半写入状态。
    # LLM: 原默认blocking=True/deadline=None保持；短窗显式False贯通原JSON/JSONL锁，拿锁/读后/下一副作用前核同一预算，不将busy视为空。
    # 函数用途: 维持该原账本步骤；到期保已提交事实并让原调用方门外处理，不回滚或重放模型。
    def repair_projections(self, receipt: GuidanceOnceReceipt, *, blocking: bool = True, deadline: float | None = None) -> None:
        check_io_deadline(deadline)
        options = {} if blocking and deadline is None else {"blocking": blocking, **({} if deadline is None else {"deadline": deadline})}
        self.ensure_turn_index(receipt, **options)
        self._ensure_input_index(receipt, **options)
        self.ensure_queue_entry(receipt.entry, **options)
        self._pending.publish(receipt, **options)
        self._retire_rebound_indexes(receipt, **options)

        check_io_deadline(deadline)
    def _write_index_reference(self, path, current, expected, *, options):
        kept = _kept_files()
        ref = kept.active_ref(path)
        if ref is not None and kept.open_transaction(kept.db_path_for_root(ref.root, "user")) is not None:
            # 978：同一 BEGIN IMMEDIATE 刚读过该用户的引用；用原 JSON 编码和受管写入口，不反向等文件锁。
            if not current and kept.exists(path):
                raise DataCorruptionError(f"guidance index reference is empty count=1: {path.name}")
            require_schema_generation(current)
            require_schema_generation(expected)
            write_private_json_file_atomic_no_newline_unlocked(path, expected, deadline=options.get("deadline"))
        elif ref is not None and options:
            with self._db_record_write(ref, path, expected, options):
                note_storage_guidance_mutation(self.storage)
            return
        else:
            write_json_file_atomic(path, expected, **options)
        note_storage_guidance_mutation(self.storage)

    # LLM: GuidanceLedger：索引只定位回执；精确回合冲突必须报错，不能覆盖其它回执的引用。
    # 函数用途: 修复精确回合的索引引用，冲突时保留原文件并报错。
    # LLM: 原默认blocking=True/deadline=None保持；短窗显式False贯通原JSON/JSONL锁，拿锁/读后/下一副作用前核同一预算，不将busy视为空。
    # 函数用途: 维持该原账本步骤；到期保已提交事实并让原调用方门外处理，不回滚或重放模型。
    def ensure_turn_index(self, receipt: GuidanceOnceReceipt, *, blocking: bool = True, deadline: float | None = None) -> None:
        check_io_deadline(deadline)
        options = {} if blocking and deadline is None else {"blocking": blocking, **({} if deadline is None else {"deadline": deadline})}
        metadata = receipt.entry.metadata if isinstance(receipt.entry.metadata, dict) else {}
        turn_id = str(metadata.get("expected_turn_id") or "").strip()
        if not turn_id:
            return
        index_path = self.storage.guidance_turn_index_path(turn_id, receipt.dedupe_key)
        expected = {
            "schema_version": "conversation_guidance_turn_ref.v1",
            "expected_turn_id": turn_id,
            "dedupe_key": receipt.dedupe_key,
        }
        report = read_json_file_report(index_path, context="conversation.guidance_turn_index.read", **options)
        check_io_deadline(deadline)
        if not blocking and report.lock_busy:
            raise BlockingIOError("guidance original JSON lock is busy")
        if report.load_error is not None:
            raise DataCorruptionError("conversation guidance turn index is unreadable")
        if report.payload:
            if report.payload != expected:
                raise DataCorruptionError("conversation guidance turn index conflicts")
            return
        self._write_index_reference(index_path, report.payload, expected, options=options)

        check_io_deadline(deadline)
    # LLM: GuidanceLedger：Gateway 输入反查只接受同一幂等身份；仅回执内明确改绑链可授权修复旧回合引用。
    # 函数用途: 为 Gateway 普通消息写反向索引，避免 guidance 已写但入口回执仍 pending 时失联。
    # LLM: 原默认blocking=True/deadline=None保持；短窗显式False贯通原JSON/JSONL锁，拿锁/读后/下一副作用前核同一预算，不将busy视为空。
    # 函数用途: 维持该原账本步骤；到期保已提交事实并让原调用方门外处理，不回滚或重放模型。
    def _ensure_input_index(self, receipt: GuidanceOnceReceipt, *, blocking: bool = True, deadline: float | None = None) -> None:
        check_io_deadline(deadline)
        options = {} if blocking and deadline is None else {"blocking": blocking, **({} if deadline is None else {"deadline": deadline})}
        metadata = receipt.entry.metadata if isinstance(receipt.entry.metadata, dict) else {}
        input_request_id = str(metadata.get("gateway_input_request_id") or "").strip()
        if not input_request_id:
            return
        index_path = self.storage.guidance_input_index_path(input_request_id)
        expected = {
            "schema_version": "conversation_guidance_input_ref.v1",
            "gateway_input_request_id": input_request_id,
            "dedupe_key": receipt.dedupe_key,
            "expected_turn_id": str(metadata.get("expected_turn_id") or "").strip(),
        }
        report = read_json_file_report(index_path, context="conversation.guidance_input_index.read", **options)
        check_io_deadline(deadline)
        if not blocking and report.lock_busy:
            raise BlockingIOError("guidance original JSON lock is busy")
        if report.load_error is not None:
            raise DataCorruptionError("conversation guidance input index is unreadable")
        if report.payload:
            if report.payload == expected:
                return
            existing_turn = str(report.payload.get("expected_turn_id") or "").strip()
            rebound_from = _guidance_rebound_from_turn_ids(receipt)
            same_identity = (
                report.payload.get("schema_version")
                == "conversation_guidance_input_ref.v1"
                and str(report.payload.get("gateway_input_request_id") or "").strip()
                == input_request_id
                and str(report.payload.get("dedupe_key") or "").strip()
                == receipt.dedupe_key
            )
            if not same_identity or existing_turn not in rebound_from:
                raise DataCorruptionError("conversation guidance input index conflicts")
        self._write_index_reference(index_path, report.payload, expected, options=options)

        check_io_deadline(deadline)
    # LLM: GuidanceLedger：调用方已修好新投影；只按回执改绑链删除旧引用，不扫描文字或猜测旧尝试。
    # 函数用途: 清除恢复改绑留下的旧 attempt 索引，避免旧回合结算时误报损坏。
    # LLM: 原默认blocking=True/deadline=None保持；短窗显式False贯通原JSON/JSONL锁，拿锁/读后/下一副作用前核同一预算，不将busy视为空。
    # 函数用途: 维持该原账本步骤；到期保已提交事实并让原调用方门外处理，不回滚或重放模型。
    def _retire_rebound_indexes(self, receipt: GuidanceOnceReceipt, *, blocking: bool = True, deadline: float | None = None) -> None:
        check_io_deadline(deadline)
        metadata = receipt.entry.metadata if isinstance(receipt.entry.metadata, dict) else {}
        current_turn = str(metadata.get("expected_turn_id") or "").strip()
        for old_turn in _guidance_rebound_from_turn_ids(receipt):
            check_io_deadline(deadline)
            if old_turn and old_turn != current_turn:
                remove_kept_or_file(
                    self.storage.guidance_turn_index_path(old_turn, receipt.dedupe_key)
                )

        check_io_deadline(deadline)
    # LLM: GuidanceLedger：队列行不可变；相同编号内容冲突报错，恢复改绑仅容许宿主回合字段变化，联测崩溃重放。
    #   落盘走私有追加（0600/0700），已有 0644 队列下次写入即收紧；内容逐字节不变。
    # 函数用途: 确保回执对应的 guidance 队列行存在且只存在一次。
    # LLM: 原默认blocking=True/deadline=None保持；短窗显式False贯通原JSON/JSONL锁，拿锁/读后/下一副作用前核同一预算，不将busy视为空。
    # 函数用途: 维持该原账本步骤；到期保已提交事实并让原调用方门外处理，不回滚或重放模型。
    def ensure_queue_entry(self, entry: GuidanceEntry, *, blocking: bool = True, deadline: float | None = None) -> None:
        self._pending.ensure_queue_entry(entry, blocking=blocking, deadline=deadline)

    @contextmanager
    def batch_receipt_guard(self, items):
        paths = set()
        for item in items:
            if not isinstance(item, dict):
                raise DataCorruptionError("conversation guidance batch item is invalid")
            key = str(item.get("dedupe_key") or "").strip()
            if key:
                paths.add(self.storage.guidance_dedupe_path(key))
        with ExitStack() as stack:
            for path in sorted(paths):
                stack.enter_context(self.receipt_guard(path))
            yield

    def validate_batch_receipts(self, items, *, label: str, validate) -> None:
        # 调用方已按路径顺序持有整批回执锁。
        seen_ids: set[str] = set()
        seen_keys: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                raise DataCorruptionError(f"conversation guidance {label} item is invalid")
            guidance_id = str(item.get("guidance_id") or "").strip()
            dedupe_key = str(item.get("dedupe_key") or "").strip()
            if not guidance_id or guidance_id in seen_ids:
                raise DataCorruptionError(f"conversation guidance {label} item id conflicts")
            seen_ids.add(guidance_id)
            if not dedupe_key:
                continue
            if dedupe_key in seen_keys:
                raise DataCorruptionError(f"conversation guidance {label} receipt key conflicts")
            seen_keys.add(dedupe_key)
            receipt_path = self.storage.guidance_dedupe_path(dedupe_key)
            receipt = self.read_receipt(receipt_path)
            metadata = (
                receipt.entry.metadata
                if receipt is not None and isinstance(receipt.entry.metadata, dict)
                else {}
            )
            validate(guidance_id, receipt, metadata)

    # LLM: GuidanceLedger：原子更新原送达索引；这是内部无幂等消息的退休事实，不能替代幂等回执的消费确认。
    # 函数用途: 原子更新非幂等内部消息的送达投影，并供确认批次修复使用。
    def mark_delivered(
        self, guidance_ids: list[str] | tuple[str, ...], *, now: float | None = None
    ) -> None:
        ids = [str(item).strip() for item in guidance_ids if str(item or "").strip()]
        if not ids:
            return
        delivered_at = now if now is not None else time.time()
        self._pending.mark_delivered(ids, delivered_at)

    # LLM: GuidanceLedger：改绑只覆盖同键、同旧回合的输入反查；修改须联测恢复中断后的索引修复。
    # 函数用途: 同步更新普通消息回执的反向索引，保证恢复后查询指向新的子代理 attempt。
    def rebind_input_index(
        self,
        receipt: GuidanceOnceReceipt,
        *,
        old_turn_id: str,
    ) -> None:
        metadata = receipt.entry.metadata if isinstance(receipt.entry.metadata, dict) else {}
        input_request_id = str(metadata.get("gateway_input_request_id") or "").strip()
        if not input_request_id:
            return
        path = self.storage.guidance_input_index_path(input_request_id)
        report = read_json_file_report(path, context="conversation.guidance_input_index.rebind")
        if report.load_error is not None:
            raise DataCorruptionError("conversation guidance input index is unreadable")
        payload = report.payload
        if payload and (
            str(payload.get("dedupe_key") or "") != receipt.dedupe_key
            or str(payload.get("expected_turn_id") or "") != old_turn_id
        ):
            raise DataCorruptionError("conversation guidance input index conflicts")
        write_json_file_atomic(
            path,
            {
                "schema_version": "conversation_guidance_input_ref.v1",
                "gateway_input_request_id": input_request_id,
                "dedupe_key": receipt.dedupe_key,
                "expected_turn_id": str(metadata.get("expected_turn_id") or ""),
            },
        )
        note_storage_guidance_mutation(self.storage)
