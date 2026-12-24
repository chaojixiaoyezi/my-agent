# LLM: 维护模型确认批次及历史投影；修改须核对确认重放、消息去重和终态恢复测试。
# 模块用途: 维护模型确认批次及历史投影。
from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from ..gateway_parts.io import (
    locked_file_transition,
    read_json_file_report,
    write_json_file_atomic,
)
from ..runtime_errors import DataCorruptionError
from .models import GuidanceEntry, MessageLogEntry
from .store_guidance_ledger import (
    GuidanceLedger,
    _kept_files,
    list_kept_or_dir_json_paths,
    note_storage_guidance_mutation,
    storage_has_turn_or_batch_rows,
)
from .store_guidance_submission import GuidanceSubmissions


# LLM: 插话写进会话历史时用的幂等键：project_transcript 写入和收口时查“历史里有没有这条插话”都只用它，格式改了两边一起变。
# 函数用途: 由插话编号生成它在会话历史里的唯一去重键。
def transcript_dedupe_key(guidance_id: str) -> str:
    return f"active-turn-input:{guidance_id}"


# LLM: 维护模型确认批次及历史投影；修改须核对确认重放、消息去重和终态恢复测试。
# 类用途: 维护模型确认批次及历史投影。
class GuidanceAcknowledgements:
    # LLM: 只接收同源 ledger、提交批次及消息幂等写入；不依赖整个 ConversationStore。
    # 函数用途: 绑定模型确认与消息投影能力，初始化不消费任何消息。
    def __init__(
        self, ledger: GuidanceLedger, *, submissions: GuidanceSubmissions,
        append_message_once: Callable[..., MessageLogEntry],
    ) -> None:
        self.ledger = ledger
        self.storage = ledger.storage
        self.submissions = submissions
        self._append_message_once = append_message_once
        self._tx_local = threading.local()

    # LLM: GuidanceAcknowledgements：模型成功后先原子提交确认批次，再修回执和消息投影；精确回合及 provider 身份不可省略。
    # 函数用途: 模型确认收到整批补充消息后，原子提交批次并把每条回执补齐为已消费。
    def consume_submitted(
        self,
        expected_turn_id: str,
        entries: list[GuidanceEntry] | tuple[GuidanceEntry, ...],
        *,
        provider_call_id: str = "",
        consuming_task_id: str = "",
        now: float | None = None,
    ) -> tuple[str, ...]:
        turn_id = str(expected_turn_id or "").strip()
        if not turn_id:
            raise ValueError("guidance provider ack requires expected_turn_id")
        prepared = tuple(
            entry for entry in entries if str(getattr(entry, "guidance_id", "") or "").strip()
        )
        if not prepared:
            return ()
        guidance_ids = tuple(str(entry.guidance_id) for entry in prepared)
        items: list[dict[str, str]] = []
        for entry in prepared:
            metadata = entry.metadata if isinstance(entry.metadata, dict) else {}
            receipt_turn = str(metadata.get("expected_turn_id") or "").strip()
            if receipt_turn and receipt_turn != turn_id:
                raise DataCorruptionError("guidance provider ack turn mismatch")
            key = str(metadata.get("dedupe_key") or "").strip()
            items.append({"guidance_id": str(entry.guidance_id), "dedupe_key": key})
        committed_at = now if now is not None else time.time()
        call_id = str(provider_call_id or "").strip()
        batch = {
            "schema_version": "conversation_guidance_ack_batch.v3",
            "expected_turn_id": turn_id,
            "items": items,
            "provider_call_id": call_id,
            "committed_at": committed_at,
            "consuming_task_id": consuming_task_id,
        }
        with self.ledger.turn_guard(turn_id):
            if call_id:
                submission_path = self.storage.guidance_submission_batch_path(turn_id, call_id)
                submission_report = read_json_file_report(
                    submission_path,
                    context="conversation.guidance_submission_batch.ack",
                )
                submission = submission_report.payload
                if (
                    submission_report.load_error is not None
                    or not submission
                    or str(submission.get("status") or "") != "submitted"
                    or str(submission.get("provider_call_id") or "") != call_id
                ):
                    raise DataCorruptionError("guidance provider ack has no submitted batch")
                self.submissions.apply_locked(submission)
            with self.ledger.batch_receipt_guard(items):
                batch_path = self.storage.guidance_ack_batch_path(turn_id, guidance_ids)
                report = read_json_file_report(batch_path, context="conversation.guidance_ack_batch.read")
                if report.load_error is not None:
                    raise DataCorruptionError("conversation guidance ack batch is unreadable")
                if report.payload:
                    stable_existing = {
                        key: report.payload.get(key)
                        for key in (
                            "schema_version",
                            "expected_turn_id",
                            "items",
                            "provider_call_id",
                        )
                    }
                    stable_batch = {key: batch.get(key) for key in stable_existing}
                    if stable_existing != stable_batch:
                        raise DataCorruptionError("conversation guidance ack batch conflicts")
                    batch = dict(report.payload)
                    committed_at = float(batch.get("committed_at") or committed_at)
                    self._apply_locked(batch)
                    self.ledger.mark_delivered(guidance_ids, now=committed_at)
                else:
                    self._validate_locked(batch)
                    kept = _kept_files()
                    batch_ref = kept.active_ref(batch_path)
                    if batch_ref is not None:
                        entries_to_project: list[GuidanceEntry] = []
                        self._tx_local.project_out = entries_to_project
                        try:
                            with kept.transaction(batch_ref.root, scope="user", durable=True):
                                write_json_file_atomic(batch_path, batch)
                                self._apply_locked(batch)
                                self.ledger.mark_delivered(guidance_ids, now=committed_at)
                        finally:
                            self._tx_local.project_out = None
                        note_storage_guidance_mutation(self.storage)
                        for entry in entries_to_project:
                            kept.after_commit(batch_ref.root, lambda e=entry: self.project_transcript(e), scope="user")
                        return guidance_ids
                    write_json_file_atomic(batch_path, batch)
                    self._apply_locked(batch)
                    self.ledger.mark_delivered(guidance_ids, now=committed_at)
        return guidance_ids

    # LLM: GuidanceAcknowledgements：调用方持回合锁；逐条核对消息、幂等键和已提交状态，禁止提交一份不可修复的确认批次。
    # 函数用途: 校验模型确认批次中的每条消息、回执键和精确回合完全对应。
    def _validate_locked(self, batch: dict[str, Any]) -> None:
        turn_id = str(batch.get("expected_turn_id") or "").strip()
        items = batch.get("items")
        if (
            batch.get("schema_version")
            not in {"conversation_guidance_ack_batch.v2", "conversation_guidance_ack_batch.v3"}
            or not turn_id
            or not isinstance(items, list)
            or not items
        ):
            raise DataCorruptionError("conversation guidance ack batch is invalid")
        provider_call_id = str(batch.get("provider_call_id") or "").strip()

        def validate(guidance_id, receipt, metadata):
            if (
                receipt is None
                or receipt.entry.guidance_id != guidance_id
                or str(metadata.get("expected_turn_id") or "").strip() != turn_id
                or receipt.status not in {"submitted", "consumed"}
                or (
                    provider_call_id
                    and receipt.status == "submitted"
                    and receipt.submission_id != provider_call_id
                )
            ):
                raise DataCorruptionError("committed guidance receipt does not match batch")

        self.ledger.validate_batch_receipts(items, label="ack", validate=validate)

    # LLM: GuidanceAcknowledgements：已确认批次是权威；逐回执锁内写消费状态并幂等补消息，已消费也须修复漏写的历史。
    # 函数用途: 把一份已校验的模型确认批次补写到各条 guidance 回执。
    def _apply_locked(self, batch: dict[str, Any]) -> None:
        self._validate_locked(batch)
        project_out = self._tx_local.__dict__.get("project_out")
        for item in batch.get("items", []):
            key = str(item.get("dedupe_key") or "").strip()
            if not key:
                continue
            receipt_path = self.storage.guidance_dedupe_path(key)
            receipt = self.ledger.read_receipt(receipt_path)
            from .guidance_reply_obligations import register

            # ACK 批次已原子提交；先发表欠账，再补消费投影，崩溃重放不丢义务。
            register(self.storage, (receipt.entry,), task_id=str(batch.get("consuming_task_id") or ""),
                     delivered=receipt.reply_delivered)
            if receipt.status != "consumed":
                receipt = replace(receipt, status="consumed", updated_at=time.time())
                self.ledger.write_receipt(receipt_path, receipt.to_dict(), writer=write_json_file_atomic)
            if project_out is not None:
                project_out.append(receipt.entry)
            else:
                self.project_transcript(receipt.entry)

    # LLM: GuidanceAcknowledgements：只由已消费回执投影消息；沿 guidance ID 幂等追加原 transcript，失败返回 False 保留恢复路径。
    # LLM: 只投影原已校验媒体小引用，不在 transcript 存图片字节或引入第二份消费账本。
    # 函数用途: 把已消费补充消息按 guidance ID 最多写入一次对应会话记录。
    def project_transcript(self, entry: GuidanceEntry) -> bool:
        metadata = entry.metadata if isinstance(entry.metadata, dict) else {}
        if metadata.get("record_in_transcript") is not True:
            return True
        guidance_id = str(entry.guidance_id or "").strip()
        thread_id = str(metadata.get("thread_id") or "").strip()
        message = str(entry.message or "").strip()
        if not guidance_id or not thread_id or not message:
            return False
        from .session_messaging import SESSION_MESSAGE_ORIGIN_KIND

        session_message = metadata.get("origin_kind") == SESSION_MESSAGE_ORIGIN_KIND
        attribution: dict[str, str] = {}
        if session_message:
            attribution.update(origin_kind=SESSION_MESSAGE_ORIGIN_KIND,
                               origin_thread_id=str(metadata.get("origin_thread_id") or ""),
                               input_kind=str(metadata.get("input_kind") or ""))
        if entry.target_type == "task" and entry.target_id:
            attribution["task_id"] = entry.target_id
        elif entry.target_type == "request" and entry.target_id:
            attribution["gateway_request_id"] = entry.target_id
        elif entry.target_type == "agent_run" and entry.target_id:
            attribution["agent_run_id"] = entry.target_id
        try:
            self._append_message_once(
                {
                    "thread_id": thread_id,
                    "role": "host" if session_message else "user",
                    "content": message,
                    "channel": str(metadata.get("channel") or "internal"),
                    "channel_message_id": str(metadata.get("channel_message_id") or ""),
                    "metadata": {
                        "kind": "session_message" if session_message else "active_turn_user_input",
                        "guidance_id": guidance_id,
                        **({"learning_source": dict(metadata["learning_source"])}
                           if metadata.get("kind") == "active_turn_user_input"
                           and isinstance(metadata.get("learning_source"), dict) else {}),
                        **attribution,
                        **({"input_media": metadata["input_media"]} if metadata.get("input_media") else {}),
                    },
                },
                dedupe_key=transcript_dedupe_key(guidance_id),
            )
        except Exception:
            return False
        return True

    # LLM: GuidanceAcknowledgements：终态结算持回合锁调用；先修已提交确认批次，再允许拒绝 pending，避免崩溃后错误退回状态。
    # 函数用途: 修复精确回合中已提交但尚未逐条落完的模型确认批次，返回损坏批次数。
    def repair_locked(self, turn_id: str) -> int:
        if not storage_has_turn_or_batch_rows(self.storage):
            return 0
        turn_digest = hashlib.sha256(turn_id.encode("utf-8")).hexdigest()
        errors = 0
        for path in list_kept_or_dir_json_paths(self.storage.guidance_ack_batches_dir / turn_digest):
            try:
                report = read_json_file_report(path, context="conversation.guidance_ack_batch.read")
                payload = report.payload
                if (
                    report.load_error is not None
                    or payload.get("schema_version")
                    not in {
                        "conversation_guidance_ack_batch.v2",
                        "conversation_guidance_ack_batch.v3",
                    }
                    or str(payload.get("expected_turn_id") or "") != turn_id
                ):
                    raise DataCorruptionError("conversation guidance ack batch is invalid")
                with self.ledger.batch_receipt_guard(payload["items"]):
                    self._apply_locked(payload)
                self.ledger.mark_delivered(
                    tuple(
                        str(item.get("guidance_id") or "")
                        for item in payload.get("items", [])
                        if isinstance(item, dict)
                    ),
                    now=float(payload.get("committed_at") or time.time()),
                )
            except Exception:
                errors += 1
        return errors
