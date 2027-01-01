from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_py_agent.agent.action_protocol import RunScope
from agent_py_agent.agent.agent_core._finalization_service import _message_tool_deliveries
from agent_py_agent.agent.agent_core.tool_call_archive_record import _compact_result_envelope
from agent_py_agent.agent.artifacts.registry import ArtifactRegistration, register_artifact
from agent_py_agent.agent.capability.channel_message_tool import SendMessageTool
from agent_py_agent.agent.conversation.host_actor import HostChannelActor
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.delivery import (
    ChannelAdapterRegistry,
    ChannelCapabilities,
    DeliveryService,
)
from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.registry import ToolRegistry, ToolRegistryParams
from agent_py_agent.tests._tool_runtime_harness import execute_registry_test_call


class _RecordingAdapter:
    supports_frozen_attachment_content = True

    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []
        self.files: list[tuple[str, Path, str]] = []
        self.send_ok = True

    def send_message(self, user_id: str, message: object) -> bool:
        self.messages.append((user_id, str(getattr(message, "content", "") or "")))
        return self.send_ok

    # LLM: 替身消费生产Delivery已经冻结的bytes，绝不替产品重新读路径或补版本证明。
    # 函数用途: 记录原路径标识及真实已冻结内容，保持已有工具回执断言。
    def send_attachment_content(self, user_id, content, *, idempotency_key="", as_image=False) -> bool:
        self.files.append((user_id, Path(content.attachment.path), idempotency_key))
        return True


class _ProviderIdempotentAdapter:
    provider_idempotent_delivery = True

    def __init__(self) -> None:
        self.attempts: list[str] = []
        self.logical_messages: dict[str, tuple[str, str]] = {}

    def send_message(self, user_id: str, message: object) -> bool:
        metadata = dict(getattr(message, "metadata", {}) or {})
        key = str(metadata.get("delivery_idempotency_key") or "")
        self.attempts.append(key)
        self.logical_messages.setdefault(
            key,
            (user_id, str(getattr(message, "content", "") or "")),
        )
        return True


def _tool(owner_root: Path) -> tuple[SendMessageTool, _RecordingAdapter]:
    channel_registry = ChannelAdapterRegistry()
    agent = SimpleNamespace(
        config=SimpleNamespace(
            feishu_app_id="",
            feishu_app_secret="",
            my_agent_owner_id="ou_current_user",
        ),
        home_paths=SimpleNamespace(
            owner_provider="feishu",
            owner_id="providers/feishu/users/ou_current_user",
            owner_home_dir=owner_root,
        ),
        delivery_service=DeliveryService(channel_registry),
        conversation_store=ConversationStore(owner_root / "conversations"),
    )
    tool = SendMessageTool(agent)
    adapter = _RecordingAdapter()
    channel_registry.register_adapter(
        "feishu",
        adapter,
        capabilities=ChannelCapabilities(text=True, reply=True, proactive=True, files=True, frozen_attachment_content=True),
    )
    return tool, adapter


def test_send_message_uses_task_registry_and_native_attachment_api(tmp_path: Path) -> None:
    owner_root = tmp_path / "owner"
    task_root = owner_root / "tasks" / "2026-07-13" / "weekly-report"
    artifact = task_root / "output" / "weekly.xlsx"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"verified workbook")
    register_artifact(
        ArtifactRegistration(
            workspace_root=task_root,
            path=artifact,
            artifact_id="weekly_report",
            status="ready",
            source="test",
        )
    )
    tool, adapter = _tool(owner_root)
    store = LocalStore(owner_root / "data" / "local.db", enable_fts=False)
    registry = _message_registry(tmp_path, store, tool)
    call_arguments = {
            "message": "给你周报。",
            "attachments": [str(artifact)],
    }
    trusted_context = {
        "run_scope": {
            "request_id": "gw-1",
            "task_id": "run-1",
            "owner_type": "user",
            "owner_id": "providers/feishu/users/ou_current_user",
        }
    }

    first = execute_registry_test_call(
        registry,
        "send_message",
        call_arguments,
        run_id="run-1",
        call_id="call-1",
        trusted_run_context=trusted_context,
    )
    second = execute_registry_test_call(
        registry,
        "send_message",
        call_arguments,
        run_id="run-1",
        call_id="call-1",
        trusted_run_context=trusted_context,
    )

    assert first.ok is True
    assert second.ok is True
    assert adapter.messages == [("ou_current_user", "给你周报。")]
    assert len(adapter.files) == 1
    assert adapter.files[0][:2] == ("ou_current_user", artifact)
    assert adapter.files[0][2]
    payload = json.loads(first.output)
    assert payload["delivery_status"] == "sent"
    assert payload["attachments"][0]["artifact_id"] == "weekly_report"
    assert str(owner_root) not in first.output
    assert "ou_current_user" not in first.output
    assert second.output == first.output
    evidence = first.metadata["handler_details"]["delivery_evidence"]
    assert evidence == {
        "schema_version": "message_tool_delivery.v1",
        "delivery_status": "sent",
        "source_owner_delivery": True,
        "channel": "feishu",
        "content": "给你周报。",
        "receipt_id": payload["receipt_id"],
        "deduplicated": False,
        "evidence_refs": [],
        "attachments": [
            {
                "artifact_id": "weekly_report",
                "path": str(artifact),
                "name": "weekly.xlsx",
                "kind": "xlsx",
                "sha256": payload["attachments"][0]["sha256"],
                "size_bytes": len(b"verified workbook"),
                "ok": True,
            }
        ],
    }
    compact = _compact_result_envelope(first)
    assert compact["delivery_evidence"] == evidence
    ctx = SimpleNamespace(
        archive_tool_calls=[
            {
                "tool": "send_message",
                "ok": True,
                "tool_result_envelope": compact,
            }
        ]
    )
    # 无真实Agent/canonical/工作attempt的旧fixture只能保留工具发送事实，不能认领后台回复槽。
    assert _message_tool_deliveries(ctx) == []
    assert (
        second.metadata["handler_details"]["delivery_evidence"]["deduplicated"]
        is True
    )
    assert second.operation is not None and second.operation.replayed is True


def test_background_evidence_scope_blocks_wrong_report_before_channel_side_effect(
    tmp_path: Path,
) -> None:
    owner_root = tmp_path / "owner"
    owner_root.mkdir()
    tool, adapter = _tool(owner_root)
    required = [
        "audit://watch-1/candidate/1:0",
        "audit://watch-1/candidate/2:0",
    ]
    scope = {
        "request_id": "request-audit-report",
        "task_id": "task-audit-report",
        "delivery_evidence_refs": required,
    }

    for provided in (
        [],
        [required[0]],
        [required[0], "audit://watch-2/candidate/9:0"],
        [*required, "audit://watch-2/candidate/9:0"],
    ):
        rejected = tool.execute(
            {
                "message": "不能发送证据不完整或夹带其他事件的报告。",
                "evidence_refs": provided,
                "__run_scope": scope,
            }
        )
        assert rejected.ok is False
        assert rejected.error_code == "TOOL_INVALID_ARGUMENTS"

    assert adapter.messages == []

    accepted = tool.execute(
        {
            "message": "这条报告只引用当前事件的完整证据。",
            "evidence_refs": list(reversed(required)),
            "__run_scope": scope,
        }
    )

    assert accepted.ok is True
    assert adapter.messages == [
        ("ou_current_user", "这条报告只引用当前事件的完整证据。")
    ]


def test_background_send_canonicalizes_scoped_evidence_misplaced_as_attachments(
    tmp_path: Path,
) -> None:
    owner_root = tmp_path / "owner"
    owner_root.mkdir()
    tool, adapter = _tool(owner_root)
    store = LocalStore(owner_root / "data" / "local.db", enable_fts=False)
    registry = _message_registry(tmp_path, store, tool)
    required = (
        "audit://watch-1/candidate/1:0",
        "audit://watch-1/candidate/2:0",
    )
    trusted_context = {
        "run_scope": {
            "request_id": "request-audit-report",
            "task_id": "task-audit-report",
            "owner_type": "user",
            "owner_id": "providers/feishu/users/ou_current_user",
            "delivery_evidence_refs": list(required),
        }
    }
    result = execute_registry_test_call(
        registry,
        "send_message",
        {
            "message": "这是当前事件的审计报告。",
            "attachments": list(required),
        },
        run_id="task-audit-report",
        call_id="call-audit-report",
        trusted_run_context=trusted_context,
    )
    corrected = execute_registry_test_call(
        registry,
        "send_message",
        {
            "message": "这是当前事件的审计报告。",
            "evidence_refs": list(required),
        },
        run_id="task-audit-report",
        call_id="call-audit-report-retry",
        trusted_run_context=trusted_context,
    )

    assert result.ok is True
    assert corrected.ok is False
    assert corrected.error_code == "TOOL_OPERATION_IDENTITY_CONFLICT"
    assert adapter.messages == [
        ("ou_current_user", "这是当前事件的审计报告。")
    ]
    assert adapter.files == []
    payload = json.loads(result.output)
    assert payload["attachments"] == []
    assert payload["evidence_refs"] == list(required)
    assert result.metadata["handler_details"]["delivery_evidence"][
        "evidence_refs"
    ] == list(required)
    assert corrected.handler_executed is False


def test_send_message_business_key_blocks_new_call_id_in_same_request(tmp_path: Path) -> None:
    owner_root = tmp_path / "owner"
    owner_root.mkdir()
    tool, adapter = _tool(owner_root)
    store = LocalStore(owner_root / "data" / "local.db", enable_fts=False)
    registry = _message_registry(tmp_path, store, tool)

    def send(request_id: str, run_id: str, call_id: str):
        return execute_registry_test_call(
            registry,
            "send_message",
            {"message": "同一条真实发送"},
            run_id=run_id,
            call_id=call_id,
            trusted_run_context={
                "run_scope": {
                    "request_id": request_id,
                    "task_id": run_id,
                    "owner_type": "user",
                    "owner_id": "providers/feishu/users/ou_current_user",
                }
            },
        )

    first = send("gw-1", "run-1", "call-1")
    same_request_new_call = send("gw-1", "run-1", "call-2")
    new_request = send("gw-2", "run-2", "call-3")

    assert first.ok and same_request_new_call.ok and new_request.ok
    assert adapter.messages == [
        ("ou_current_user", "同一条真实发送"),
        ("ou_current_user", "同一条真实发送"),
    ]
    assert same_request_new_call.operation is not None
    assert same_request_new_call.operation.replayed is True
    assert new_request.operation is not None
    assert new_request.operation.replayed is False


def test_send_message_accepts_run_scope_json_projection_for_empty_evidence_refs(
    tmp_path: Path,
) -> None:
    owner_root = tmp_path / "owner"
    owner_root.mkdir()
    tool, adapter = _tool(owner_root)
    store = LocalStore(owner_root / "data" / "local.db", enable_fts=False)
    registry = _message_registry(tmp_path, store, tool)
    trusted_scope = RunScope(
        request_id="gw-cli-1",
        task_id="run-cli-1",
        run_id="run-cli-1",
        owner_type="user",
        owner_id="providers/feishu/users/ou_current_user",
        delivery_evidence_refs=(),
    ).to_dict()

    result = execute_registry_test_call(
        registry,
        "send_message",
        {"message": "普通 CLI 回复"},
        run_id="run-cli-1",
        call_id="call-cli-1",
        trusted_run_context={"run_scope": trusted_scope},
    )

    assert trusted_scope["delivery_evidence_refs"] == []
    assert result.ok is True
    assert adapter.messages == [("ou_current_user", "普通 CLI 回复")]


def test_ambiguous_send_failure_is_not_executed_again(tmp_path: Path) -> None:
    owner_root = tmp_path / "owner"
    owner_root.mkdir()
    tool, adapter = _tool(owner_root)
    adapter.send_ok = False
    store = LocalStore(owner_root / "data" / "local.db", enable_fts=False)
    registry = _message_registry(tmp_path, store, tool)

    def send(call_id: str):
        return execute_registry_test_call(
            registry,
            "send_message",
            {"message": "只应尝试一次"},
            run_id="run-ambiguous",
            call_id=call_id,
            trusted_run_context={
                "run_scope": {
                    "request_id": "gw-ambiguous",
                    "task_id": "run-ambiguous",
                    "owner_type": "user",
                    "owner_id": "providers/feishu/users/ou_current_user",
                }
            },
        )

    first = send("call-1")
    second = send("call-2")

    assert first.error_code == "TOOL_OPERATION_OUTCOME_UNKNOWN"
    assert second.error_code == "TOOL_OPERATION_OUTCOME_UNKNOWN"
    assert adapter.messages == [("ou_current_user", "只应尝试一次")]
    record = store.list_tool_operations(owner_id="providers/feishu/users/ou_current_user")
    assert len(record) == 1 and record[0].status == "unknown"


def test_provider_send_then_operation_store_crash_recovers_without_duplicate_message(
    tmp_path: Path,
) -> None:
    owner_root = tmp_path / "owner"
    owner_root.mkdir()
    channel_registry = ChannelAdapterRegistry()
    adapter = _ProviderIdempotentAdapter()
    channel_registry.register_adapter(
        "feishu",
        adapter,
        capabilities=ChannelCapabilities(
            text=True,
            reply=True,
            proactive=True,
            provider_idempotency=True,
        ),
    )
    agent = SimpleNamespace(
        config=SimpleNamespace(
            feishu_app_id="",
            feishu_app_secret="",
            my_agent_owner_id="ou_current_user",
        ),
        home_paths=SimpleNamespace(
            owner_provider="feishu",
            owner_id="providers/feishu/users/ou_current_user",
            owner_home_dir=owner_root,
        ),
        delivery_service=DeliveryService(channel_registry),
        conversation_store=ConversationStore(owner_root / "conversations"),
    )
    tool = SendMessageTool(agent)
    real_store = LocalStore(owner_root / "data" / "local.db", enable_fts=False)

    class _FinishOnceUnavailableStore:
        def __init__(self) -> None:
            self.failures_left = 1

        def claim_tool_operation(self, request):
            return real_store.claim_tool_operation(request)

        def finish_tool_operation(self, request):
            if self.failures_left:
                self.failures_left -= 1
                raise OSError("simulated crash before terminal operation write")
            return real_store.finish_tool_operation(request)

        def __getattr__(self, name: str):
            return getattr(real_store, name)

    registry = _message_registry(
        tmp_path,
        _FinishOnceUnavailableStore(),
        tool,
    )

    def send(run_id: str, call_id: str):
        return execute_registry_test_call(
            registry,
            "send_message",
            {"message": "同一条崩溃恢复通知"},
            run_id=run_id,
            call_id=call_id,
            trusted_run_context={
                "run_scope": {
                    "request_id": "gw-provider-crash",
                    "task_id": run_id,
                    "owner_type": "user",
                    "owner_id": "providers/feishu/users/ou_current_user",
                }
            },
        )

    first = send("run-before-crash", "call-1")
    with patch(
        "agent_py_agent.agent.local_storage.tool_operations._operation_holder_is_live",
        return_value=False,
    ):
        recovered = send("run-after-crash", "call-2")

    assert first.error_code == "TOOL_OPERATION_OUTCOME_UNKNOWN"
    assert recovered.ok is True
    assert len(adapter.attempts) == 2
    assert adapter.attempts[0] == adapter.attempts[1]
    assert list(adapter.logical_messages.values()) == [
        ("ou_current_user", "同一条崩溃恢复通知")
    ]
    records = real_store.list_tool_operations(
        owner_id="providers/feishu/users/ou_current_user"
    )
    assert len(records) == 1
    assert records[0].status == "succeeded"
    assert records[0].generation == 2


def _message_registry(
    root: Path,
    store: object,
    tool: SendMessageTool,
) -> ToolRegistry:
    registry = ToolRegistry(
        ToolRegistryParams(
            workspace_root=root,
            max_chars=6000,
            max_entries=200,
            max_matches=50,
            web_max_chars=12000,
            http_timeout=30,
            catalog_limit=20,
            retrieval_limit=3,
            vector_search_enabled=False,
            operation_store=store,
            operation_store_required=True,
            operation_owner_id="providers/feishu/users/ou_current_user",
        )
    )
    registry.register(tool)
    return registry


def test_send_message_rejects_unregistered_or_cross_owner_file(tmp_path: Path) -> None:
    owner_root = tmp_path / "owner"
    owner_root.mkdir()
    outside = tmp_path / "other-owner" / "secret.txt"
    outside.parent.mkdir()
    outside.write_text("secret", encoding="utf-8")
    tool, adapter = _tool(owner_root)

    result = tool.execute({"attachments": [str(outside)]})

    assert result.ok is False
    assert result.error_code == "ARTIFACT_NOT_REGISTERED"
    assert adapter.messages == []
    assert adapter.files == []


def test_send_message_rejects_file_changed_after_registration(tmp_path: Path) -> None:
    owner_root = tmp_path / "owner"
    task_root = owner_root / "tasks" / "2026-07-13" / "report"
    artifact = task_root / "output" / "report.pdf"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"first")
    register_artifact(
        ArtifactRegistration(
            workspace_root=task_root,
            path=artifact,
            artifact_id="report",
            status="ready",
        )
    )
    artifact.write_bytes(b"changed")
    tool, adapter = _tool(owner_root)

    result = tool.execute({"attachments": [str(artifact)]})

    assert result.ok is False
    assert result.error_code == "ARTIFACT_VALIDATION_FAILED"
    assert adapter.files == []


def test_send_message_is_registered_but_hidden_without_proactive_owner_route(
    tmp_path: Path,
) -> None:
    agent = SimpleAgent(
        AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home")),
        tmp_path,
    )

    names = {spec.name for spec in agent.tools.specs(include_orchestration=True)}
    relevant = {spec.name for spec in agent.tools.find_relevant_specs("把刚才生成的文件发我")}
    snapshot = agent.tools.runtime_snapshot(run_id="local-chat")

    assert "send_message" in agent.tools.tools
    assert "send_message" not in names
    assert "send_message" not in relevant
    # 450 起：没有已绑定接收人时给模型明确的 DELIVERY_TARGET_MISSING 原因，不再是笼统的通道不可用。
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract

    contract = error_contract("DELIVERY_TARGET_MISSING")
    assert ("send_message", contract.code, contract.recovery_hint) in snapshot.unavailable_tools
    assert agent.tools.tools["send_message"]._delivery is agent.delivery_service


def test_send_message_is_visible_when_owner_has_a_proactive_route(tmp_path: Path) -> None:
    owner_root = tmp_path / "owner"
    owner_root.mkdir()
    tool, _adapter = _tool(owner_root)
    store = LocalStore(owner_root / "data" / "local.db", enable_fts=False)
    registry = _message_registry(tmp_path, store, tool)

    snapshot = registry.runtime_snapshot(run_id="feishu-turn")

    assert tool.availability().available is True
    assert "send_message" in snapshot.available_tool_names
    assert "send_message" in {
        spec.name for spec in registry.specs(include_orchestration=True, runtime_snapshot=snapshot)
    }


# LLM: 终端或话题里发到飞书的话落在私聊主线，主线的会话要知道；主线自己发的已在历史里，不重复记。
# 函数用途: 从指定来源发一条消息，返回私聊会话里多出来的话。
def _private_chat_after_send(tmp_path, source, *, known=True, sends=1):
    owner_root = tmp_path / "owner"
    owner_root.mkdir(parents=True)
    tool, adapter = _tool(owner_root)
    agent, home = tool.agent, tool.agent.home_paths
    threads = agent.conversation_store.threads
    chat = {"channel": "feishu", "channel_user_id": "ou_current_user", "canonical_user_id": "me",
            "owner_id": home.owner_id, "owner_home": str(owner_root)}
    topic = threads.get_or_create({**chat, "channel_conversation_id": "oc_main:thread:omt_topic"})
    split = threads.get_or_create({**chat, "channel_conversation_id": "oc_main:thread:om_quoted"})
    main = threads.get_or_create({**chat, "channel_conversation_id": "oc_main"}) if known else None
    origin = {"topic": topic, "main": main, "split": split, "monitor": main, "child": main}.get(source)
    actor = None if origin is None else HostChannelActor(home.owner_id, origin.thread_id, "gw-9", "feishu",
        origin.channel_bindings[0].channel_conversation_id, "ou_current_user")
    # 监控那一轮和子代理带着主线的发起人，但在自己的会话里跑。
    scope = {"conversation_thread_id": "thread-own-round" if origin is None or source == "monitor" else origin.thread_id,
             **({"agent_thread_id": "thread-own-child"} if source == "child" else {})}
    agent._current_run_params = SimpleNamespace(host_channel_actor=actor, task_attributes=scope, run_id="run-9", task_id="", request_id="gw-9")
    with patch("agent_py_agent.agent.capability.channel_message_tool._delegated_origin_send_blocked", return_value=False):
        for _ in range(sends):
            result = tool.execute({"message": "周报做好了，第二条要您定。", "attachments": []})
            assert result.ok, result.output
    assert len(adapter.messages) == sends
    return [] if main is None else [row.content for row in agent.conversation_store.messages.recent(main.thread_id, limit=10)]


def test_message_sent_from_terminal_or_topic_is_known_to_the_private_chat(tmp_path: Path) -> None:
    note = "[主动通知摘要]\n周报做好了，第二条要您定。"
    assert _private_chat_after_send(tmp_path / "terminal", "") == [note]
    assert _private_chat_after_send(tmp_path / "topic", "topic") == [note]
    assert _private_chat_after_send(tmp_path / "again", "", sends=2) == [note]


# 监控用“发消息”工具发来的急事、子代理发来的结果、升级前引用拆出的会话发来的话，都显示在私聊主线里。
def test_message_sent_by_a_monitor_round_or_a_child_is_known_to_the_private_chat(tmp_path: Path) -> None:
    note = "[主动通知摘要]\n周报做好了，第二条要您定。"
    for source in ("monitor", "child", "split"):
        assert _private_chat_after_send(tmp_path / source, source) == [note], source


# 群里的监控用工具往群里发：建监控的人在群里的那段会话要知道，别的群和私聊不受影响。
def test_message_a_group_monitor_sends_into_the_group_is_known_to_its_creator(tmp_path: Path) -> None:
    (tmp_path / "owner").mkdir()
    tool, _adapter = _tool(tmp_path / "owner")
    agent, home = tool.agent, tool.agent.home_paths
    home.owner_id, home.owner_kind = "providers/feishu/groups/oc_group", "group"
    group = agent.conversation_store.threads.get_or_create({"channel": "feishu", "channel_conversation_id": "oc_group",
        "channel_user_id": "ou_current_user", "canonical_user_id": "me", "owner_id": home.owner_id, "owner_home": str(home.owner_home_dir)})
    agent._current_run_params = SimpleNamespace(run_id="run-9", task_id="", request_id="gw-9",
        host_channel_actor=HostChannelActor(home.owner_id, group.thread_id, "gw-9", "feishu", "oc_group", "ou_current_user"),
        task_attributes={"conversation_thread_id": "thread-own-round"})
    with patch("agent_py_agent.agent.capability.channel_message_tool._delegated_origin_send_blocked", return_value=False):
        assert tool.execute({"message": "接口又被打了。", "attachments": []}).ok
    assert [row.content for row in agent.conversation_store.messages.recent(group.thread_id, limit=10)] == ["[主动通知摘要]\n接口又被打了。"]


def test_message_sent_from_the_private_chat_itself_is_not_noted_twice(tmp_path: Path) -> None:
    assert _private_chat_after_send(tmp_path / "main", "main") == []


def test_message_is_still_sent_when_there_is_no_private_chat_or_the_note_fails(tmp_path: Path, caplog) -> None:
    assert _private_chat_after_send(tmp_path / "unknown", "", known=False) == []
    # 会话记录在 SQLite 里：磁盘满、库正忙时抛的是 sqlite3 的错误。消息已经送达，工具仍要报成功，否则模型会再发一遍。
    for name, error in (("disk", OSError("disk")), ("busy", sqlite3.OperationalError("database is locked"))):
        caplog.clear()
        with patch("agent_py_agent.agent.conversation.origin_notice_sync.note_in_window", side_effect=error):
            assert _private_chat_after_send(tmp_path / name, "") == []
        assert any("WINDOW_NOTE_FAILED" in entry.getMessage() for entry in caplog.records), name
