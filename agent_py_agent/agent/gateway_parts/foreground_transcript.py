# LLM: 本模块消费已清洗的前台 chunk，复用会话公开过程映射；精确请求来自宿主，不拥有审批、模型或任务状态。
# 退休model_delta不能写同会话公开片；完整committed正文和canonical归档保持原来源。
# 模块用途: 把前台思考、工具和候选回复同步给同会话窗口，最终快照随 canonical final 保存。

from __future__ import annotations

import threading
from collections.abc import Mapping

from ..conversation.background_transcript import (
    BackgroundTranscriptSink,
    public_background_transcript_text,
)
from .request_binding import gateway_request_is_active_turn_recovery


# LLM: 一个 sink 对应一个已认领的前台请求；锁保护显示顺序，默认后台/child 映射不改变候选正文策略。
# 类用途: 适配 Gateway 的公开事件，并用稳定块编号让最终消息接替临时流式回复。
class GatewayForegroundTranscriptSink(BackgroundTranscriptSink):
    # LLM: request 必须是宿主更新 task binding 的原对象；临时 display request 不得代替真实 Gateway ID。
    # 函数用途: 初始化独立显示片与完整块容器，不创建模型调用或第二份持久正文。
    def __init__(self, agent: object, *, thread_id: str, request_id: str, request: dict, task_id: str = "") -> None:
        self._host_request = request
        attempt_id = request.get("execution_attempt_id")
        self._gateway_recovery = (
            {"request_id": request_id, "execution_attempt_id": attempt_id}
            if gateway_request_is_active_turn_recovery(request, request_id) and isinstance(attempt_id, str) and attempt_id else None
        )
        super().__init__(agent, thread_id=thread_id, task_id=task_id, gateway_request_id=request_id)
        self._lock = threading.RLock()
        self._candidate_id = ""
        self._closed = False
        self._prepared = False

    def _event(
        self,
        kind: str,
        phase: str,
        block_id: str,
        payload: Mapping[str, object],
        *,
        thinking_archive: str = "",
        withhold_record: bool = False,
        live: bool = True,
    ) -> None:
        # bg-main 只是显示编号；明确恢复事实随检查点持久化，环形流丢失后仍可交接显示。
        if self._gateway_recovery is not None:
            payload = {**payload, "gateway_recovery": dict(self._gateway_recovery)}
        super()._event(
            kind, phase, block_id, payload, thinking_archive=thinking_archive,
            withhold_record=withhold_record, live=live,
        )

    # LLM: 只校验 exact 宿主关联；任务晋升不能把旧 task 冻结在显示流里，也不允许冲突事件跨会话投递。
    # 函数用途: 跟随本请求真实 task 绑定；畸形或不匹配时停止本次显示更新，不改变运行状态。
    def _bind_task(self) -> bool:
        binding = self._host_request.get("conversation_runtime")
        if binding is None:
            return True
        if not isinstance(binding, dict) or binding.get("thread_id") != self.thread_id or binding.get("request_id") != self.gateway_request_id:
            return False
        self.task_id = str(binding.get("task_id") or "")
        return True

    # LLM: raw kind/typed payload 是映射依据；忽略普通 runtime prose 和 permission，后者仍只有原审批入口。
    # 函数用途: 将前台流接到现有思考、工具、Compact、重连和插话消费展示，不复制 CLI adapter。
    def __call__(self, event: dict[str, object]) -> None:
        with self._lock:
            if self._closed or self._prepared or not self._bind_task():
                return
            self._consume_event(event)

    # LLM: 调用方持锁；旧model_delta不再公开，完整committed final仅同ID活动段更新并等canonical唯一freeze，普通后台/child不变。
    # 函数用途: 分派已确认过程和完整终答候选，保原快照恢复且不重放旧未提交raw。
    def _consume_event(self, event: dict[str, object]) -> None:
        kind = event.get("kind")
        text_writer = {"thinking_delta": self.write_thinking_delta}.get(kind)
        if text_writer is not None:
            text_writer(str(event.get("text") or ""))
            return
        structured = {
            "tool_progress": ("progress", self.write_progress),
            "tool_input_progress": ("progress", self.write_tool_input_progress),
            "context_window_compacted": ("context_compaction", self.write_context_compaction),
            "conversation_compaction_progress": ("compact_progress", self.write_conversation_compact_progress),
            "host_notice": ("notice", self.write_host_notice),
        }.get(kind)
        if structured is not None:
            value = event.get(structured[0])
            if isinstance(value, dict):
                structured[1](value)
            return
        if kind == "assistant_thinking":
            reference = event.get("display_archive_ref")
            self.write_thinking(
                str(event.get("text") or ""), duration_seconds=float(event.get("duration_seconds") or 0),
                display_archive_ref=reference if isinstance(reference, dict) else None,
                history_incomplete=event.get("history_incomplete") is True,
            )
            return
        if kind == "assistant_commentary":
            self._model_text = str(event.get("text") or "")
            self._flush_model_commentary(canonical_message_id=str(event.get("canonical_message_id") or ""))
            return
        if kind == "assistant_final" and isinstance(event.get("model_source"), dict):
            if not self._candidate_id:
                self.write_model(str(event.get("text") or ""))
            self._model_text = str(event.get("text") or "")
            self._event("assistant_delta", "updated", self._candidate_id,
                        {"text": self._model_text, "replace_text": True})
            return
        if kind == "tool_input_reset":
            self._clear_tool_input_progress()
            return
        if kind == "runtime_progress" and isinstance(event.get("retry"), dict):
            self.write_provider_retry(**_retry_forward_params(event["retry"]))
            return
        if kind == "conversation_compacted":
            generation = max(0, int(event.get("compact_generation") or 0))
            if generation:
                self._event("compact_boundary", "completed", f"{self.request_id}:compact:{generation}", {"compact_generation": generation})
                self.begin_model_attempt(generation)
            return
        if kind == "active_turn_input_submitted":
            # 已提交与已消费走同一条转发路径,但语义严格更弱:它只表示这批输入已进入本次提供方
            # 调用的 prompt,重连客户端据此立刻重建用户行,不得据此清等待项或结算回复欠账。
            ids = event.get("client_message_ids")
            rows = event.get("messages")
            self.submit_active_turn_input(
                tuple(ids) if isinstance(ids, list) else (),
                provider_call_id=str(event.get("provider_call_id") or ""),
                client_messages=tuple((row.get("message_id", ""), row.get("text", "")) for row in rows if isinstance(row, dict)) if isinstance(rows, list) else (),
            )
            return
        if kind == "active_turn_input_consumed":
            ids = event.get("client_message_ids")
            rows = event.get("messages")
            self.complete_active_turn_input(
                tuple(ids) if isinstance(ids, list) else (),
                client_messages=tuple((row.get("message_id", ""), row.get("text", "")) for row in rows if isinstance(row, dict)) if isinstance(rows, list) else (),
            )

    # LLM: 宿主提示只来自 Gateway 结构化 host_notice 事件；同会话其他窗口显示成灰色系统行，并随最终快照保存供历史回放
    #   （有快照的回合，历史回放不再按元数据重复生成）。缺编号或正文时忽略。副作用：发布显示事件、写检查点。
    # 函数用途: 把一条宿主提示同步给同会话窗口。
    def write_host_notice(self, notice: dict[str, object]) -> None:
        text, notice_id = str(notice.get("text") or "").strip(), str(notice.get("notice_id") or "").strip()
        if text and notice_id:
            self._event("system_message", "completed", f"{self.request_id}:host-notice:{notice_id}", {"text": text})

    # LLM: 增量已由 Gateway 清洗；不做 strip 破坏分片边界，不把候选块写进 canonical transcript。
    # 函数用途: 实时显示正在生成的候选回复；之后的真实工具边界或 canonical final 决定如何收口。
    def write_model(self, text: str) -> None:
        if not text:
            return
        if not self._candidate_id:
            self._assistant_index += 1
            self._candidate_id = f"{self.request_id}:assistant:{self._assistant_index}"
            self._event("assistant_started", "started", self._candidate_id, {})
        self._model_text += text
        self._event("assistant_delta", "delta", self._candidate_id, {"text": text})

    # LLM: 全量 commentary 接替同一候选 ID；丢增量时也能终态恢复，不以文字相等判重。
    # 函数用途: 在工具边界把候选文字固定为过程说明，下一段回复使用新编号。
    def _flush_model_commentary(self, *, canonical_message_id: str = "") -> None:
        content = public_background_transcript_text(self._model_text, limit=0)
        if content:
            if not self._candidate_id:
                self._assistant_index += 1
                self._candidate_id = f"{self.request_id}:assistant:{self._assistant_index}"
            self._event(
                "assistant_completed",
                "completed",
                self._candidate_id,
                {
                    "text": content,
                    "process": True,
                    **({"canonical_message_id": canonical_message_id} if canonical_message_id else {}),
                },
            )
            if not canonical_message_id:
                self._committed_commentary.append(content)
        elif self._candidate_id:
            self._event("assistant_discarded", "interrupted", self._candidate_id, {})
        self._candidate_id = ""
        self._model_text = ""

    # LLM: typed 插话边界只丢弃未确认候选；正式用户消息仍由消费回执和 canonical store 负责。
    # 函数用途: 防止用户插话之前的半句混进之后的回复，不删除任何稳定历史。
    def begin_active_turn_input(self, client_message_ids: tuple[str, ...]) -> None:
        with self._lock:
            if self._closed or self._prepared:
                return
            if self._candidate_id:
                self._event("assistant_discarded", "interrupted", self._candidate_id, {})
            self._candidate_id = ""
            super().begin_active_turn_input(client_message_ids)

    # LLM: 仅在存在可信最终结果时冻结完整显示片；候选不提前删除，canonical final 按精确 ID 原子接替。
    # 函数用途: 向正常持久化和延迟补交返回同一快照，不增加模型调用或改写原生上下文。
    def prepare_final(self) -> dict:
        with self._lock:
            if not self._bind_task() or self._closed:
                return {}
            super().finish()
            self._prepared = True
            snapshot = self.display_history_snapshot()
            snapshot.update(task_id=self.task_id, gateway_request_id=self.gateway_request_id)
            if self._candidate_id:
                snapshot["live_final_block_id"] = self._candidate_id
            return snapshot

    # LLM: 流关闭不是任务终态；没有可信 final 时只清当前显示片的活动块，未知工具不伪装执行成功。
    # 函数用途: 取消/异常后收起孤立动画；成功片等待 canonical final 接替候选，close 可重复调用。
    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            if not self._prepared:
                super().finish()
                self._event("transcript_stream_closed", "interrupted", f"{self.request_id}:stream", {})
            self._closed = True


# LLM: chunk 里的 retry 载荷按结构化字段转成下游 sink 参数；final 收口把 final/error_code 打包进
#   params，普通重试不传该参数，保持与只认旧五字段的老 sink 兼容。判断只看字段，不解析文案。
# 函数用途: 把 Gateway 流的重试事件转成 BackgroundTranscriptSink 的调用参数。
def _retry_forward_params(retry: dict) -> dict:
    forwarded: dict[str, object] = {
        "attempt": int(retry.get("attempt") or 1),
        "total": int(retry.get("total") or 1),
        "delay_seconds": float(retry.get("wait_seconds") or 0),
    }
    if retry.get("final") is True:
        forwarded["params"] = {"final": True, "error_code": str(retry.get("error_code") or "")}
    return forwarded
