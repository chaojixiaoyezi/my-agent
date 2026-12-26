# LLM: 终态、恢复和网络重试共用旧/新 turn 排序及原回执；可按原目标类型/编号收口，联测消费、取消与半写重试。
# 模块用途: 收口精确回合或目标的消息并恢复未提交消息，避免同名任务误拒及重复排队。
from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ..gateway_parts.io import (
    read_json_file_report,
    write_json_file_atomic,
)
from ..runtime_errors import DataCorruptionError
from .message_scan import find_message_dedupe
from .models import GuidanceEntry, normalize_guidance_target_type
from .session_messaging import (
    SESSION_MESSAGE_ORIGIN_KIND,
    SESSION_MESSAGE_RELEASE_LIMIT,
    SESSION_MESSAGE_RELEASE_LIMIT_REACHED,
    SESSION_TASK_ORIGIN_KIND,
)
from .store_guidance_acknowledgements import GuidanceAcknowledgements, transcript_dedupe_key
from .store_guidance_ledger import (
    GuidanceLedger,
    list_kept_or_dir_json_paths,
    remove_kept_or_file,
    storage_has_turn_or_batch_rows,
)
from .store_guidance_records import (
    GuidanceOnceReceipt,
    _legacy_prompt_submission_unknown_receipt,
    _rebound_guidance_receipt,
)
from .store_guidance_submission import GuidanceSubmissions
from .wake_poison import WAKE_VERDICT_FAILURE, verdict_for_error

logger = logging.getLogger(__name__)


# LLM: 只改绑已确认失效且尚未提交模型的消息；修改须核对回执指纹、索引修复和跨尝试隔离。
# 类用途: 只改绑已确认失效且尚未提交模型的消息。
class GuidanceRebinding:
    # LLM: 逐条改绑只依赖同源账本；外层调用方必须先按顺序持有所有旧、新回合锁。
    # 函数用途: 绑定恢复改绑所需的回执和投影能力，不执行恢复或写盘。
    def __init__(self, ledger: GuidanceLedger) -> None:
        self.ledger = ledger
        self.storage = ledger.storage

    # LLM: GuidanceRebinding：外层已持有所有旧、新回合锁；逐条累计结构化结果，坏回执不能改变其它消息身份。
    # 函数用途: 批量执行已加锁的插话恢复，并把每种结果累计进同一结构化摘要。
    def rebind_entries_locked(
        self,
        entries: list[GuidanceEntry],
        *,
        dead_turn_ids: set[str],
        recovered_turn_id: str,
        summary: dict[str, Any],
    ) -> None:
        for entry in entries:
            outcome = self._safe_rebind_one(
                entry,
                dead_turn_ids=dead_turn_ids,
                recovered_turn_id=recovered_turn_id,
            )
            if outcome == "error":
                summary["errors"] += 1
            elif outcome == "rebound":
                summary["rebound"] += 1
                summary["rebound_guidance_ids"].append(entry.guidance_id)
            elif outcome:
                summary[outcome] += 1

    # LLM: GuidanceRebinding：单条异常折入错误计数；恢复调用方须按错误数关闭失败路径，不能伪造改绑成功。
    # 函数用途: 安全执行单条插话改绑，将异常折成明确的 error 结果供上层统一处理。
    def _safe_rebind_one(
        self,
        entry: GuidanceEntry,
        *,
        dead_turn_ids: set[str],
        recovered_turn_id: str,
    ) -> str:
        try:
            return self._rebind_one(
                entry,
                dead_turn_ids=dead_turn_ids,
                recovered_turn_id=recovered_turn_id,
            )
        except Exception:
            return "error"

    # LLM: GuidanceRebinding：外层持旧、新回合锁，内层锁定回执；仅尚未提交且属于失效尝试的消息可写新绑定及索引。
    # 函数用途: 原子处理一条待恢复插话，区分安全改绑、旧旁路投递不明和已提交不明三种结果。
    def _rebind_one(
        self,
        entry: GuidanceEntry,
        *,
        dead_turn_ids: set[str],
        recovered_turn_id: str,
    ) -> str:
        metadata = entry.metadata if isinstance(entry.metadata, dict) else {}
        dedupe_key = str(metadata.get("dedupe_key") or "").strip()
        if not dedupe_key:
            return ""
        receipt_path = self.storage.guidance_dedupe_path(dedupe_key)
        with self.ledger.receipt_guard(receipt_path):
            receipt = self.ledger.read_receipt(receipt_path)
            if receipt is None or receipt.entry.guidance_id != entry.guidance_id:
                raise DataCorruptionError("conversation guidance receipt entry mismatch")
            receipt_metadata = (
                dict(receipt.entry.metadata)
                if isinstance(receipt.entry.metadata, dict)
                else {}
            )
            old_turn_id = str(receipt_metadata.get("expected_turn_id") or "").strip()
            if old_turn_id not in dead_turn_ids:
                return ""
            if receipt.status == "submitted":
                return (
                    "legacy_submission_unknown"
                    if receipt.migration.get("legacy_runner_prompt_delivery")
                    else "submitted_unknown"
                )
            if receipt.status not in {"pending", "reserved"}:
                return ""
            if receipt.status == "reserved" and receipt.attempt_id != old_turn_id:
                raise DataCorruptionError("reserved guidance attempt does not match dead turn")
            delivered_at = float(
                self.ledger.delivered_at(receipt.entry.guidance_id)
            )
            if delivered_at > 0:
                migrated = _legacy_prompt_submission_unknown_receipt(
                    receipt,
                    old_turn_id=old_turn_id,
                    delivered_at=delivered_at,
                )
                self.ledger.write_receipt(receipt_path, migrated.to_dict(), writer=write_json_file_atomic)
                return "legacy_submission_unknown"
            self.write_rebound_locked(receipt, recovered_turn_id=recovered_turn_id)
            return "rebound"

    # LLM: 调用者已持有全部旧/新 turn 与原 receipt 锁，并证明未提交；先写权威回执，索引失败可从回执修复。
    # 函数用途: 共用一次消息改绑的持久写入顺序，供恢复和网络重试接续使用。
    def write_rebound_locked(
        self, receipt: GuidanceOnceReceipt, *, recovered_turn_id: str,
    ) -> GuidanceOnceReceipt:
        old_turn_id = str(receipt.entry.metadata.get("expected_turn_id") or "")
        rebound = _rebound_guidance_receipt(
            receipt, old_turn_id=old_turn_id, recovered_turn_id=recovered_turn_id,
        )
        self.ledger.write_receipt(self.storage.guidance_dedupe_path(receipt.dedupe_key), rebound.to_dict(), writer=write_json_file_atomic)
        self.ledger.ensure_turn_index(rebound)
        self.ledger.rebind_input_index(rebound, old_turn_id=old_turn_id)
        remove_kept_or_file(self.storage.guidance_turn_index_path(old_turn_id, receipt.dedupe_key))
        return rebound


# LLM: 恢复可接续确认死亡轮的 reserved，网络重试仅接 fresh pending；两者保持独立资格、同一回执与写入顺序。
# 类用途: 协调消息终态、失效回合恢复和网络重试中的准确接续。
class GuidanceRecovery:
    # LLM: 终态先修提交再修确认；队列读取能力显式提供，不读取整个 Store 或猜测尝试身份。
    # 函数用途: 组装结束、释放与恢复操作所需的同源组件，初始化不改变持久状态。
    def __init__(
        self, ledger: GuidanceLedger, *, submissions: GuidanceSubmissions,
        acknowledgements: GuidanceAcknowledgements,
        recent_report: Callable[..., tuple[list[GuidanceEntry], list[dict[str, Any]]]],
    ) -> None:
        self.ledger = ledger
        self.storage = ledger.storage
        self.submissions = submissions
        self.acknowledgements = acknowledgements
        self._recent_report = recent_report
        self._rebinding = GuidanceRebinding(ledger)

    # LLM: GuidanceRecovery：终态与运行循环共用回合锁；先修已提交批次，只结算该回合索引，联测取消与确认竞争。
    #   release_task_body 只由后台片异常结束且任务没被取消时传 True（派活正文退回给同一任务号的重跑），前台终态保持默认。
    #   failure 是这一回合没正常结束的那个异常（前台终态与后台收尾都传；没有异常传 None）：只用来决定这次释放计不计次
    #   （failure_counts_toward_release_limit），不改变释放与否。返回计数项见 TURN_END_SUMMARY_KEYS；续跑上限收口改走 settle_dead_turn。
    #   target 由调用方的结构化生命周期事实指定；请求结束不能连带收口同名、仍活跃的 task guidance。
    # 函数用途: 回合或指定目标结束时原子结算尚未消费的补充消息，写回执并返回状态计数。
    def reject_pending(
        self,
        expected_turn_id: str,
        *,
        reject_reserved: bool = False,
        release_task_body: bool = False,
        failure: BaseException | None = None,
        target: tuple[str, str] | None = None,
    ) -> dict[str, int]:
        turn_id = str(expected_turn_id or "").strip()
        if not turn_id:
            return dict.fromkeys(TURN_END_SUMMARY_KEYS, 0)
        with self.ledger.turn_guard(turn_id):
            return self.settle_turn_locked(
                turn_id,
                TurnEndSettlement(
                    reject_reserved, release_task_body, failure_counts_toward_release_limit(failure),
                    target=target,
                ),
            )

    # LLM: GuidanceRecovery：只给续跑上限收口用（Gateway 启动恢复已证明提交插话的进程死亡）。等于 reject_pending(reject_reserved=True)
    #   再加上：确认批次修复后仍停在 submitted 的插话也收成终态（settle_dead_submission），用户的插话不会悄悄悬着、也不会送两遍。
    #   副作用同 reject_pending：持回合锁写回执；返回 TURN_END_SUMMARY_KEYS 各项计数。
    #   target 保留原邮箱类型/编号边界；运输回合死亡不证明同名持久任务已经终结。
    # 函数用途: 续跑上限收口时结算已证明死亡的原目标，连随进程死掉的已提交插话一起定终态。
    def settle_dead_turn(self, expected_turn_id: str, *, target: tuple[str, str] | None = None) -> dict[str, int]:
        turn_id = str(expected_turn_id or "").strip()
        if not turn_id:
            return dict.fromkeys(TURN_END_SUMMARY_KEYS, 0)
        with self.ledger.turn_guard(turn_id):
            return self.settle_turn_locked(
                turn_id, TurnEndSettlement(reject_reserved=True, settle_dead_submissions=True, target=target),
            )

    # LLM: GuidanceRecovery：调用方已证明尝试死亡；提交结果未知始终保留，只有尚未越过模型提交边界的预留可释放。
    # 函数用途: 在请求租约已确认失效后，把尚未开始模型提交的预留消息恢复为可再次认领。
    def release_reserved(
        self,
        expected_turn_id: str,
        *,
        dead_attempt_id: str = "",
    ) -> dict[str, int]:
        turn_id = str(expected_turn_id or "").strip()
        summary: dict[str, Any] = {
            "released": 0,
            "released_guidance_ids": [],
            "submitted": 0,
            "errors": 0,
        }
        if not turn_id:
            return summary
        expected_attempt = str(dead_attempt_id or "").strip()
        with self.ledger.turn_guard(turn_id):
            summary["errors"] += self.submissions.repair_locked(
                turn_id
            )
            if not storage_has_turn_or_batch_rows(self.storage):
                return summary
            turn_digest = hashlib.sha256(turn_id.encode("utf-8")).hexdigest()
            index_dir = self.storage.guidance_turn_index_dir / turn_digest
            for index_path in list_kept_or_dir_json_paths(index_dir):
                self._release_reserved_index_locked(
                    index_path, turn_id=turn_id, expected_attempt=expected_attempt, summary=summary,
                )
        return summary

    # LLM: 只在 Gateway 启动恢复、同一回合要重跑时调用：提交这些消息的进程已经不在。工具只在确认批次写下之后才执行，
    #   所以没有确认批次的提交没有产生任何效果；第一句会重新交给模型，跟着它的补充消息也重新交。先补确认批次，
    #   模型已经采纳的收成已消费，不会退回。坏批次、坏回执各自跳过，不挡住这一轮。
    # 函数用途: 进程死后重跑同一回合前，把发出去没得到答复、以及只预留过的补充消息退回待认领。
    def release_dead_turn(self, turn_id: str) -> dict[str, int]:
        summary: dict[str, Any] = {"released": 0, "released_guidance_ids": [], "submitted": 0, "errors": 0}
        with self.ledger.turn_guard(turn_id):
            summary["errors"] += self.submissions.repair_locked(turn_id)
            summary["errors"] += self.acknowledgements.repair_locked(turn_id)
            for index_path, receipt in self._turn_receipts_locked(turn_id):
                if receipt.status == "submitted":
                    self.submissions.reject_dead_locked(turn_id, receipt.submission_id)
                self._release_reserved_index_locked(index_path, turn_id=turn_id, expected_attempt="", summary=summary)
        return summary

    # LLM: 只读，不改账；确认批次已由恢复或原执行补进回执。按提交先后排，重跑时模型看到的次序和上次一样。
    # 函数用途: 列出已经并进这一回合、模型看过的补充消息。
    def consumed_in_turn(self, turn_id: str) -> list[GuidanceEntry]:
        with self.ledger.turn_guard(turn_id):
            receipts = [receipt for _, receipt in self._turn_receipts_locked(turn_id) if receipt.status == "consumed"]
        receipts.sort(key=lambda receipt: (receipt.submitted_at, receipt.entry.created_at))
        return [receipt.entry for receipt in receipts]

    # LLM: 调用方持回合锁；只认回执里记的回合，索引指到别处的跳过。
    # 函数用途: 读出本回合索引里的全部回执，坏的记日志后跳过。
    def _turn_receipts_locked(self, turn_id: str) -> list[tuple[Path, GuidanceOnceReceipt]]:
        if not storage_has_turn_or_batch_rows(self.storage):
            return []
        rows = []
        for index_path in list_kept_or_dir_json_paths(
            self.storage.guidance_turn_index_dir / hashlib.sha256(turn_id.encode("utf-8")).hexdigest()
        ):
            report = read_json_file_report(index_path, context="conversation.guidance_turn_index.read")
            receipt_path = self.storage.guidance_dedupe_path(str(report.payload.get("dedupe_key") or ""))
            try:
                with self.ledger.receipt_guard(receipt_path):
                    receipt = self.ledger.read_receipt(receipt_path)
            # keep: 一条坏回执不能挡住整个回合重跑，原件留着，日志写明是哪一条。
            except DataCorruptionError as error:
                logger.warning("GUIDANCE_RECEIPT_SKIPPED turn_id=%s index=%s error=%s", turn_id, index_path.name, error)
                continue
            if receipt is not None and receipt.entry.metadata.get("expected_turn_id") == turn_id:
                rows.append((index_path, receipt))
        return rows

    # LLM: 候选新轮尚未落盘；按排序取得旧/新 turn，修原提交/确认，再持 receipt 复读。reserve_turn 只准预留准确身份，不得启动 runner。
    # 函数用途: 网络重试仅为仍待处理的同一消息准备接续，避免旧 pending 快照在消费后多排执行轮。
    def prepare_pending_replay(
        self, dedupe_key: str, *, expected_turn_id: str, recovered_turn_id: str,
        reserve_turn: Callable[[], None],
    ) -> tuple[GuidanceOnceReceipt, bool]:
        if not dedupe_key or not expected_turn_id or not recovered_turn_id:
            raise ValueError("guidance replay requires receipt and exact turn ids")
        with ExitStack() as stack:
            for turn_id in sorted({expected_turn_id, recovered_turn_id}):
                stack.enter_context(self.ledger.turn_guard(turn_id))
            errors = self.submissions.repair_locked(expected_turn_id)
            errors += self.acknowledgements.repair_locked(expected_turn_id)
            if errors:
                raise DataCorruptionError("guidance replay batch repair is incomplete")
            receipt_path = self.storage.guidance_dedupe_path(dedupe_key)
            with self.ledger.receipt_guard(receipt_path):
                receipt = self.ledger.read_receipt(receipt_path)
                if receipt is None or receipt.dedupe_key != dedupe_key:
                    raise DataCorruptionError("guidance replay receipt is unavailable")
                if receipt.status != "pending":
                    return receipt, False
                if receipt.entry.metadata.get("expected_turn_id") != expected_turn_id:
                    raise DataCorruptionError("guidance replay binding changed")
                reserve_turn()
                if recovered_turn_id != expected_turn_id:
                    receipt = self._rebinding.write_rebound_locked(
                        receipt, recovered_turn_id=recovered_turn_id,
                    )
                return receipt, True

    # LLM: GuidanceRecovery 调用方持回合锁；本函数逐条锁回执并累计结果，坏索引不能释放别的尝试，联测部分提交恢复。
    # 函数用途: 结算一个回合索引对应的预留消息；只释放尚未提交且匹配失效尝试的回执。
    def _release_reserved_index_locked(
        self, index_path: Path, *, turn_id: str, expected_attempt: str,
        summary: dict[str, Any],
    ) -> None:
        index_report = read_json_file_report(
            index_path,
            context="conversation.guidance_turn_index.release",
        )
        dedupe_key = str(index_report.payload.get("dedupe_key") or "").strip()
        if index_report.load_error is not None or not dedupe_key:
            summary["errors"] += 1
            return
        receipt_path = self.storage.guidance_dedupe_path(dedupe_key)
        try:
            with self.ledger.receipt_guard(receipt_path):
                receipt = self.ledger.read_receipt(receipt_path)
                metadata = (
                    receipt.entry.metadata
                    if receipt is not None and isinstance(receipt.entry.metadata, dict)
                    else {}
                )
                if (
                    receipt is None
                    or str(metadata.get("expected_turn_id") or "").strip() != turn_id
                ):
                    summary["errors"] += 1
                    return
                if receipt.status == "submitted":
                    summary["submitted"] += 1
                    return
                if receipt.status != "reserved" or (
                    expected_attempt and receipt.attempt_id != expected_attempt
                ):
                    return
                self.ledger.write_receipt(
                    receipt_path,
                    replace(
                        receipt,
                        status="pending",
                        attempt_id="",
                        submitted_at=0.0,
                        updated_at=time.time(),
                    ).to_dict(),
                )
                summary["released"] += 1
                summary["released_guidance_ids"].append(receipt.entry.guidance_id)
        except Exception:
            summary["errors"] += 1


    # LLM: GuidanceRecovery：旧尝试身份由运行账本提供；先按排序锁全部相关回合再修提交批次，不从消息正文推断归属。
    # 函数用途: 子代理崩溃重启时，把尚未提交模型的插话安全改绑到新 attempt，避免消息永久卡住或重复执行。
    def rebind_unsubmitted(
        self,
        target_type: str,
        target_id: str,
        *,
        dead_turn_ids: list[str] | tuple[str, ...] | set[str],
        recovered_turn_id: str,
    ) -> dict[str, Any]:
        normalized_type = normalize_guidance_target_type(target_type)
        normalized_target = str(target_id or "").strip()
        recovered = str(recovered_turn_id or "").strip()
        dead = {
            str(item or "").strip()
            for item in dead_turn_ids
            if str(item or "").strip() and str(item or "").strip() != recovered
        }
        summary: dict[str, Any] = {
            "rebound": 0,
            "rebound_guidance_ids": [],
            "legacy_submission_unknown": 0,
            "submitted_unknown": 0,
            "errors": 0,
        }
        if not normalized_type or not normalized_target or not recovered or not dead:
            return summary
        entries, load_errors = self._recent_report(
            normalized_type,
            normalized_target,
            limit=0,
            include_delivered=True,
        )
        summary["errors"] += len(load_errors)
        with ExitStack() as stack:
            for turn_id in sorted({*dead, recovered}):
                stack.enter_context(self.ledger.turn_guard(turn_id))
            for turn_id in sorted(dead):
                summary["errors"] += self.submissions.repair_locked(
                    turn_id
                )
            self._rebinding.rebind_entries_locked(
                entries,
                dead_turn_ids=dead,
                recovered_turn_id=recovered,
                summary=summary,
            )
        return summary

    # LLM: GuidanceRecovery：调用方必须持 guidance 回合锁；若凭 task 终态结算还须持该 task 锁。
    #   先修提交再修确认，只结算指定目标，内部请求的旧投影同样遵守目标范围；不重入非重入文件锁。
    # 函数用途: 在已持有回合锁时逐条结算当前回合索引，不扩大调用方已经确认的结束范围。
    def settle_turn_locked(self, turn_id: str, settlement: TurnEndSettlement) -> dict[str, int]:
        summary = dict.fromkeys(TURN_END_SUMMARY_KEYS, 0)
        summary["errors"] += self.submissions.repair_locked(
            turn_id
        )
        summary["errors"] += self.acknowledgements.repair_locked(turn_id)
        turn_digest = hashlib.sha256(turn_id.encode("utf-8")).hexdigest()
        index_dir = self.storage.guidance_turn_index_dir / turn_digest
        if settlement.dedupe_keys is not None:
            indexes = tuple(self.storage.guidance_turn_index_path(turn_id, key) for key in sorted(settlement.dedupe_keys))
        elif not storage_has_turn_or_batch_rows(self.storage):
            indexes = ()
        else:
            indexes = tuple(list_kept_or_dir_json_paths(index_dir))
        for index_path in indexes:
            index_report = read_json_file_report(
                index_path,
                context="conversation.guidance_turn_index.read",
            )
            dedupe_key = str(index_report.payload.get("dedupe_key") or "").strip()
            if index_report.load_error is not None or not dedupe_key:
                summary["errors"] += 1
                continue
            if settlement.dedupe_keys is not None and dedupe_key not in settlement.dedupe_keys:
                continue
            try:
                outcomes = self._settle_turn_receipt(dedupe_key, turn_id, settlement)
            except Exception:
                outcomes = ("errors",)
            if "released" in outcomes:
                # 已释放给下一回合：这一回合的索引不再指向它，下一回合认领时会绑到自己名下。
                remove_kept_or_file(index_path)
            _count_outcomes(summary, outcomes)
        # Internal non-idempotent request guidance has no receipt state. The
        # delivered projection is its only durable retirement fact, so close it
        # under the same exact-turn guard instead of letting stop replay it.
        if settlement.dedupe_keys is not None:
            return summary
        entries, load_errors = self._recent_report(
            "request",
            turn_id,
            limit=0,
            include_delivered=False,
        )
        legacy_ids = tuple(
            entry.guidance_id
            for entry in entries
            if (settlement.target is None or settlement.target == (entry.target_type, entry.target_id))
            and not str(
                (entry.metadata if isinstance(entry.metadata, dict) else {}).get("dedupe_key")
                or ""
            ).strip()
        )
        if legacy_ids:
            self.ledger.mark_delivered(legacy_ids)
            summary["retired_legacy"] += len(legacy_ids)
        summary["errors"] += len(load_errors)
        return summary

    # LLM: GuidanceRecovery：调用方持回合锁；这里再持回执锁，只处理绑定在本回合上的回执。pending/已预留（reject_reserved）的
    #   按 settle_unconsumed_receipt 收尾（会话消息释放；派活正文在 release_task_body 时退回给同一回合号；其余 rejected）。
    #   已提交的只有 settle_dead_submissions（续跑上限收口：提交它的进程已证明死亡，确认批次已先修复）时才收口，见
    #   settle_dead_submission；否则和已消费的一样原样计数。返回用于汇总计数的结果名元组（turn_end_labels）："released" 表示
    #   已退回 pending（调用方删本回合索引，再认领时补回），"errors" 表示回执缺失或绑定对不上。目标不匹配不结算。副作用：写回执。
    # 函数用途: 回合收尾时结算本回合索引里的一条补充消息回执。
    def _settle_turn_receipt(self, dedupe_key: str, turn_id: str, settlement: TurnEndSettlement) -> tuple[str, ...]:
        receipt_path = self.storage.guidance_dedupe_path(dedupe_key)
        with self.ledger.receipt_guard(receipt_path):
            receipt = self.ledger.read_receipt(receipt_path)
            metadata = receipt.entry.metadata if receipt is not None and isinstance(receipt.entry.metadata, dict) else {}
            if receipt is None or str(metadata.get("expected_turn_id") or "").strip() != turn_id:
                return ("errors",)
            if settlement.target is not None and settlement.target != (receipt.entry.target_type, receipt.entry.target_id):
                return ()
            settled = _turn_end_settled(receipt, turn_id, settlement, self.storage)
            if settled is None:
                return (receipt.status,)
            self.ledger.write_receipt(receipt_path, settled.to_dict(), writer=write_json_file_atomic)
        return turn_end_labels(settled, dead=settlement.settle_dead_submissions and receipt.status == "submitted")

    # LLM: GuidanceRecovery：本回合索引里被收口拒收、又没有入口请求号的插话（migration.closeout_replay=="pending"）就是
    #   “内容还没着落”的那些。Gateway 收口要先按结构化字段决定给它们排备用下一轮还是发提示，再逐条回标终值，避免同一轮
    #   回合重跑时重复排队。只读回执级字段，不读正文，也不写盘（回标走 mark_closeout_replay）。
    # 函数用途: 列出本回合被收口拒收、还没定下有没有接续的插话回执。
    def closeout_replay_receipts(self, turn_id: str) -> list[GuidanceOnceReceipt]:
        normalized = str(turn_id or "").strip()
        if not normalized or not storage_has_turn_or_batch_rows(self.storage):
            return []
        bucket = self.storage.guidance_turn_index_dir / hashlib.sha256(
            normalized.encode("utf-8")
        ).hexdigest()
        paths = list_kept_or_dir_json_paths(bucket)
        if not paths:
            return []
        with self.ledger.turn_guard(normalized):
            receipts = (self._read_closeout_replay_receipt(path, normalized) for path in paths)
            return [receipt for receipt in receipts if receipt is not None]

    # LLM: GuidanceRecovery：调用方持回合锁；给一条“等收口重放”的回执落终值（replay_queued 已排成备用下一轮 /
    #   replay_unavailable 重放不了、已给用户提示），防止同一轮收口重跑时重复排队或重复提示。回执已经不是 pending 标记
    #   （比如被别的路径改过）就不动它。
    # 函数用途: 把一条“等收口重放”的回执标记成收口已经处理过。
    def mark_closeout_replay(self, dedupe_key: str, outcome: str) -> None:
        if not dedupe_key or not outcome:
            return
        receipt_path = self.storage.guidance_dedupe_path(dedupe_key)
        with self.ledger.receipt_guard(receipt_path):
            receipt = self.ledger.read_receipt(receipt_path)
            if receipt is None or receipt.migration.get("closeout_replay") != CLOSEOUT_REPLAY_PENDING:
                return
            migration = {**dict(receipt.migration), "closeout_replay": outcome}
            self.ledger.write_receipt(receipt_path, replace(receipt, migration=migration).to_dict(), writer=write_json_file_atomic)

    # LLM: GuidanceRecovery：调用方持回合锁；按“回执级”结构化字段判定，坏回执和绑定对不上的一律跳过，不影响本回合收口。
    # 函数用途: 读出一条仍等收口重放的插话回执，其余情况返回 None。
    def _read_closeout_replay_receipt(self, index_path: Path, turn_id: str) -> GuidanceOnceReceipt | None:
        report = read_json_file_report(index_path, context="conversation.guidance_turn_index.read")
        dedupe_key = str(report.payload.get("dedupe_key") or "").strip()
        if report.load_error is not None or not dedupe_key:
            return None
        receipt_path = self.storage.guidance_dedupe_path(dedupe_key)
        with self.ledger.receipt_guard(receipt_path):
            receipt = self.ledger.read_receipt(receipt_path)
        if receipt is None or not closeout_replay_pending(receipt, turn_id):
            return None
        return receipt

    # LLM: GuidanceRecovery：只释放尚未认领的回执；在 migration 记录旧回合，不改参与指纹的 entry，也不释放已提交消息。
    # 函数用途: 回合结束时释放仍未被任何轮次认领的补充消息，使其可被后续轮次接手。
    def release_unclaimed(self, turn_id: str) -> int:
        normalized = str(turn_id or "").strip()
        if not normalized or not storage_has_turn_or_batch_rows(self.storage):
            return 0
        bucket = self.storage.guidance_turn_index_dir / hashlib.sha256(
            normalized.encode("utf-8")
        ).hexdigest()
        paths = list_kept_or_dir_json_paths(bucket)
        if not paths:
            return 0
        released = 0
        for path in paths:
            try:
                report = read_json_file_report(
                    path, context="conversation.guidance_turn_index.read"
                )
                payload = report.payload
                if report.load_error is not None or not payload:
                    continue
                dedupe_key = str(payload.get("dedupe_key") or "").strip()
                if not dedupe_key or str(payload.get("expected_turn_id") or "") != normalized:
                    continue
                receipt_path = self.storage.guidance_dedupe_path(dedupe_key)
                with self.ledger.receipt_guard(receipt_path):
                    receipt = self.ledger.read_receipt(receipt_path)
                    if receipt is None or receipt.status != "pending":
                        continue
                    metadata = (
                        receipt.entry.metadata
                        if isinstance(receipt.entry.metadata, dict)
                        else {}
                    )
                    if str(metadata.get("expected_turn_id") or "").strip() != normalized:
                        continue
                    # entry.metadata 参与回执行/投影一致性校验与正文指纹，这里一个字都不改；
                    # 释放只记在回执自己的 migration 上（receipt 级字段，不进 entry）。
                    migration = dict(receipt.migration)
                    released_ids = list(migration.get("released_turn_ids") or [])
                    if normalized not in released_ids:
                        released_ids.append(normalized)
                    migration["released_turn_ids"] = released_ids[-20:]
                    updated = replace(
                        receipt,
                        updated_at=time.time(),
                        migration=migration,
                    )
                    self.ledger.write_receipt(receipt_path, updated.to_dict(), writer=write_json_file_atomic)
                    released += 1
                remove_kept_or_file(path)
            except Exception:
                # 释放是兜底恢复动作：单条损坏不能打断回合收口，也不能影响其他插话。
                continue
        return released


# LLM: 回合没消费就结束（/stop、报错、崩溃）时，pending/已预留回执的唯一收尾规则：插话等普通回执照旧转 rejected
#   （Gateway 输入对账会把被拒插话重新排成请求）；会话消息改为释放回 pending，在回执自己的 migration.released_turn_ids 记下
#   这一回合，下一回合按跨回合例外正式认领（认领时改绑到那一回合）——否则回执永久 rejected，内容只靠被停回合留在历史里的
#   那段输入碰巧可见（2026-09-29 真实链路实测）。释放按次计数（migration.release_count），不按回合去重：同一条唤醒重跑
#   用同一个回合号，按回合去重时它反复失败永远到不了上限。只有会让回合崩溃的失败才计次（settlement.count_release，
#   判据见 failure_counts_toward_release_limit）：计次的失败在已计满 SESSION_MESSAGE_RELEASE_LIMIT 次后再发生时转 rejected，
#   migration.rejection_code 记 SESSION_MESSAGE_RELEASE_LIMIT_REACHED，防止一条会让回合崩溃的消息无限循环；不计次的结束
#   （超时、429、连接、环境故障、/stop、取消、正常结束）只释放，不计次也不会被拒，瞬时和环境故障不丢消息。
#   已提交（submitted）的回执调用方不会传进来：提交结果未知，释放会重复消费。派活正文默认不释放：任务被取消后释放会让
#   前台回合认领到已取消任务的正文；只有后台派活片非取消的失败（调用方按结构化任务状态判定后传 release_task_body）才退回
#   pending，且不记 released_turn_ids、不授权跨回合，只有同一回合号（即同一 session_task_id）的重跑能认领，次数与上限同上。
#   只改回执级字段，entry.metadata 不动（参与正文指纹）。纯函数，不写盘。
# 函数用途: 决定一条没被消费的回执在回合结束时是释放（退回 pending），还是转 rejected。
def settle_unconsumed_receipt(
    receipt: GuidanceOnceReceipt, turn_id: str, settlement: TurnEndSettlement, *, now: float,
) -> GuidanceOnceReceipt:
    metadata = receipt.entry.metadata if isinstance(receipt.entry.metadata, dict) else {}
    origin_kind = str(metadata.get("origin_kind") or "").strip()
    if origin_kind == SESSION_MESSAGE_ORIGIN_KIND:
        return _release_or_reject(receipt, settlement, now=now, authorized_turn_id=turn_id)
    if origin_kind == SESSION_TASK_ORIGIN_KIND and settlement.release_task_body:
        return _release_or_reject(receipt, settlement, now=now, authorized_turn_id="")
    return replace(
        receipt,
        status="rejected",
        submission_id="",
        updated_at=now,
        migration=_mark_closeout_replay(dict(receipt.migration), metadata),
    )


# LLM: 回合收尾拒收、且回执没有入口请求号（gateway_input_request_id）时，在回执自己的 migration 记下
#   "等收口重放"（closeout_replay=pending）：Gateway 收口（settle_gateway_inputs_for_turn）会读这个结构化标记，
#   给可重放的插话经同一个入口回执排成下一轮、给重放不了的留宿主提示；有入口回执的插话不走这条（入口对账本来
#   就会把它排成下一轮）。只写回执级字段，entry.metadata 一个字不动（参与正文指纹）。纯函数，不写盘。
# 函数用途: 给没有入口回执的被拒插话记一条"等收口重放"的迁移标记。
def _mark_closeout_replay(migration: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    if str(metadata.get("gateway_input_request_id") or "").strip():
        return migration
    return {**migration, "closeout_replay": "pending"}


# 回执级迁移标记：这条插话被收口拒收、内容还没着落，等 Gateway 收口决定是排备用下一轮还是给用户提示。
CLOSEOUT_REPLAY_KEY = "closeout_replay"
CLOSEOUT_REPLAY_PENDING = "pending"
CLOSEOUT_REPLAY_QUEUED = "replay_queued"
CLOSEOUT_REPLAY_UNAVAILABLE = "replay_unavailable"


# LLM: Gateway 收口用它挑出“还没着落”的插话：只认回执级结构化字段——rejected 终态、绑定在本回合、被收口时打了
#   closeout_replay=pending、且没有入口请求号（有请求号的插话由入口对账排成备用下一轮，不走这条）。不读正文。
# 函数用途: 判断一条回执是不是被收口拒收、还等接续的插话。
def closeout_replay_pending(receipt: GuidanceOnceReceipt, turn_id: str) -> bool:
    if receipt.status != "rejected" or receipt.migration.get(CLOSEOUT_REPLAY_KEY) != CLOSEOUT_REPLAY_PENDING:
        return False
    metadata = receipt.entry.metadata if isinstance(receipt.entry.metadata, dict) else {}
    expected = str(metadata.get("expected_turn_id") or "").strip()
    if expected != str(turn_id or "").strip() or not expected:
        return False
    return not str(metadata.get("gateway_input_request_id") or "").strip()


# LLM: settle_unconsumed_receipt 的释放分支：只有 settlement.count_release 时才计次（migration.release_count 加一），计次的失败在
#   已计满 SESSION_MESSAGE_RELEASE_LIMIT 次后再发生时转 rejected 带码；不计次时只释放、不改次数、也不会被拒。authorized_turn_id
#   非空时把它记进 released_turn_ids，授权别的回合跨回合认领（会话消息），为空时不授权（派活正文）。纯函数。
# 函数用途: 把一条没消费的回执退回 pending（该计次时计一次），计次的失败次数用满时改为 rejected。
def _release_or_reject(
    receipt: GuidanceOnceReceipt, settlement: TurnEndSettlement, *, now: float, authorized_turn_id: str,
) -> GuidanceOnceReceipt:
    migration = dict(receipt.migration)
    release_count = migration.get("release_count")
    release_count = release_count if type(release_count) is int and release_count > 0 else 0
    if settlement.count_release and release_count >= SESSION_MESSAGE_RELEASE_LIMIT:
        migration["rejection_code"] = SESSION_MESSAGE_RELEASE_LIMIT_REACHED
        return replace(receipt, status="rejected", submission_id="", updated_at=now, migration=migration)
    if authorized_turn_id:
        released = [str(item) for item in (migration.get("released_turn_ids") or []) if str(item or "").strip()]
        if authorized_turn_id not in released:
            released.append(authorized_turn_id)
        migration["released_turn_ids"] = released
    if settlement.count_release:
        migration["release_count"] = release_count + 1
    return replace(receipt, status="pending", attempt_id="", submission_id="", submitted_at=0.0,
                   updated_at=now, migration=migration)


# LLM: 回合结束时收尾一条回执要用的四个结构化开关：reject_reserved（持回合锁的终态可以收已预留的回执）、release_task_body
#   （后台片非取消的失败时派活正文退回给同一任务号）、count_release（这次没消费就结束计不计入释放上限）、
#   settle_dead_submissions（只有续跑上限收口传 True：提交它的进程已证明死亡，已提交未确认的插话也要收成终态）。
#   target 可将结算限定于原目标类型/编号，避免请求终态扩大为持久任务终态。
# 类用途: 一次回合收尾对补充消息回执的处理方式和精确目标范围。
@dataclass(frozen=True)
class TurnEndSettlement:
    reject_reserved: bool = False
    release_task_body: bool = False
    count_release: bool = False
    settle_dead_submissions: bool = False
    target: tuple[str, str] | None = None
    # None 保留整回合语义；显式键集只结算调用方在同 M 锁内确证的原回执。
    dedupe_keys: frozenset[str] | None = None


# reject_pending 返回的计数项：原有各终态计数，加上续跑上限收口时的 dead_submissions（收口的已提交未确认插话）、
# recorded_in_transcript（其中历史里已有、记成已消费的）、backup_turns（拒收后会由入口回执排成“备用下一轮”的）。
TURN_END_SUMMARY_KEYS = ("rejected", "released", "reserved", "submitted", "consumed", "retired_legacy", "errors",
                         "dead_submissions", "recorded_in_transcript", "backup_turns")


# LLM: 只认结构化事实：插话要写进历史（record_in_transcript）、有会话和编号，且会话历史里已有它的幂等键
#   （transcript_dedupe_key，和确认后写历史用的同一个）。读历史文件只比去重键，不读正文；历史读不出来时抛错，由调用方按坏账处理、
#   不改回执（宁可留着也不重复送达）。
# 函数用途: 判断一条插话的内容是不是已经写进了会话历史。
def _recorded_in_transcript(storage: object, entry: GuidanceEntry) -> bool:
    metadata = entry.metadata if isinstance(entry.metadata, dict) else {}
    thread_id = str(metadata.get("thread_id") or "").strip()
    guidance_id = str(entry.guidance_id or "").strip()
    if metadata.get("record_in_transcript") is not True or not thread_id or not guidance_id:
        return False
    path = storage.message_path(thread_id)
    return path.exists() and find_message_dedupe(path, transcript_dedupe_key(guidance_id)) is not None


# LLM: 续跑上限收口（settle_dead_submissions）时对“已提交、确认批次已修复仍没有、提交它的进程已死”的插话：
#   历史里已有它（recorded）就收成 consumed，migration.settle_reason=recorded_in_transcript，不再起备用下一轮（否则模型看到两遍）；
#   历史里没有，就和没被取走的一样按 settle_unconsumed_receipt 收尾（TUI/IM 插话拒收 → 入口回执排成备用下一轮）。
#   两种都在 migration.dead_submission 记下死掉的那次提交（提交编号、认领尝试）。纯函数，不写盘。
# 函数用途: 给一条随进程死掉的已提交插话定终态：已在历史里就算已消费，不在就按未消费拒收或释放。
def settle_dead_submission(
    receipt: GuidanceOnceReceipt, turn_id: str, settlement: TurnEndSettlement, *, recorded: bool,
) -> GuidanceOnceReceipt:
    now = time.time()
    migration = {**receipt.migration,
                 "dead_submission": {"submission_id": receipt.submission_id, "attempt_id": receipt.attempt_id}}
    if recorded:
        return replace(receipt, status="consumed", updated_at=now,
                       migration={**migration, "settle_reason": "recorded_in_transcript"})
    return settle_unconsumed_receipt(replace(receipt, migration=migration), turn_id, settlement, now=now)


# LLM: 回合收尾对一条回执的处置规则：续跑上限收口时已提交的走 settle_dead_submission（先查历史里有没有它）；pending，以及
#   reject_reserved 时的 reserved（Gateway 终态持回合锁，证明它没有原子提交批次）走 settle_unconsumed_receipt；其余返回 None，
#   调用方原样计数。会读会话历史的去重键（_recorded_in_transcript），不写盘。
# 函数用途: 决定一条回执在回合收尾时要不要改、改成什么。
def _turn_end_settled(
    receipt: GuidanceOnceReceipt, turn_id: str, settlement: TurnEndSettlement, storage: object,
) -> GuidanceOnceReceipt | None:
    if settlement.settle_dead_submissions and receipt.status == "submitted":
        return settle_dead_submission(receipt, turn_id, settlement,
                                      recorded=_recorded_in_transcript(storage, receipt.entry))
    if receipt.status == "pending" or (settlement.reject_reserved and receipt.status == "reserved"):
        return settle_unconsumed_receipt(receipt, turn_id, settlement, now=time.time())
    return None


# 函数用途: 把一条回执的收口结果计数累加进 reject_pending 的汇总，只认汇总里已有的计数名。
def _count_outcomes(summary: dict[str, int], outcomes: tuple[str, ...]) -> None:
    for outcome in outcomes:
        if outcome in summary:
            summary[outcome] += 1


# LLM: 计数名只由结构化终态推出：退回 pending 记 released，其余记终态名；随进程死掉的已提交插话另记 dead_submissions，
#   其中按已在历史记成 consumed 的再记 recorded_in_transcript；拒收且带入口请求号（gateway_input_request_id）的另记 backup_turns，
#   因为入口对账会把它排成备用下一轮。
# 函数用途: 把一条回执的收口结果翻成 reject_pending 汇总里的计数名。
def turn_end_labels(settled: GuidanceOnceReceipt, *, dead: bool) -> tuple[str, ...]:
    labels = ["released" if settled.status == "pending" else settled.status]
    if dead:
        labels.append("dead_submissions")
        if settled.status == "consumed":
            labels.append("recorded_in_transcript")
    metadata = settled.entry.metadata if isinstance(settled.entry.metadata, dict) else {}
    if settled.status == "rejected" and str(metadata.get("gateway_input_request_id") or "").strip():
        labels.append("backup_turns")
    return tuple(labels)


# LLM: 回合没消费就结束时这次释放计不计次，唯一判据是唤醒毒丸的错误分类 wake_poison.verdict_for_error（两层同一个权威，
#   3a 2026-09-29 裁定）：只有毒丸会计数的失败（程序错误、未分类异常等会让回合崩溃的）计次；瞬时（超时、429、连接）、环境级
#   （401/402/403/404/407、配置、额度用完）、用户 /stop 与取消（中断类）不计次；没有异常（正常结束、宿主收尾、恢复）也不计次。
# 函数用途: 判断一次回合失败是否计入会话消息与派活正文的释放上限。
def failure_counts_toward_release_limit(failure: BaseException | None) -> bool:
    return failure is not None and verdict_for_error(failure).kind == WAKE_VERDICT_FAILURE
