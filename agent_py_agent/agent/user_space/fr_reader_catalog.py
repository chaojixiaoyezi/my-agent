"""各版旧源码的读取面（含上层调用、路径交付和保留检查），不是可加载的执行入口。

路径相对于 agent_py_agent/；三棵树分别是 c43cce1cd、1c0e8c325、155d6e71a。
共用组仅列一次。版本差异按该版本源码核对，不从当前安装内容推断旧版。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Readers:
    main: tuple[str, ...]
    previous: tuple[str, ...]
    intranet: tuple[str, ...]

    def __post_init__(self):
        for paths in (self.main, self.previous, self.intranet):
            if (not paths or len(paths) != len(set(paths))
                    or any(not p.startswith(('agent/', 'cli/')) or not p.endswith('.py') for p in paths)):
                raise ValueError('FR_RELEASE_READER_COVERAGE_REQUIRED')

    def for_release(self, release: str) -> tuple[str, ...]:
        return {'main': self.main, '20261217.1': self.previous, '20261208.1': self.intranet}[release]


def _readers(common, *, recent='', main='', previous='', intranet=''):
    shared = tuple(common.split())
    newer = shared + tuple(recent.split())
    return Readers(newer + tuple(main.split()), newer + tuple(previous.split()), shared + tuple(intranet.split()))


SHORT_BODY = _readers(
    """
    agent/conversation/history_index.py
    agent/gateway_parts/request_history.py
    agent/agent_core/cli_run_conversation.py
    agent/local_storage/records.py
    agent/local_storage/search.py
    agent/local_storage/maintenance.py
    agent/local_storage/shadow_rebuild.py
    agent/local_storage/ledger_redaction.py
    agent/local_storage/fts_downgrade_flat.py
    agent/user_space/home_daily_memory_query.py
    cli/local_doctor.py
    cli/local_status_snapshot.py
    cli/local_repair_commands.py
    agent/local_storage/store.py
    agent/local_storage/events.py
    agent/user_space/owner_maintenance.py
    """,
    recent="""
    agent/local_storage/short_body_export.py
    agent/local_storage/short_body_inventory.py
    agent/user_space/local_store_short_body.py
    """,
)

LONG_BODY = _readers(
    """
    agent/conversation/history_index.py
    agent/gateway_parts/request_history.py
    agent/agent_core/cli_run_conversation.py
    agent/local_storage/records.py
    agent/local_storage/search.py
    agent/local_storage/maintenance.py
    agent/local_storage/shadow_rebuild.py
    agent/local_storage/ledger_redaction.py
    agent/local_storage/fts_downgrade_flat.py
    agent/user_space/home_daily_memory_query.py
    cli/local_doctor.py
    cli/local_status_snapshot.py
    cli/local_repair_commands.py
    agent/local_storage/store.py
    agent/local_storage/events.py
    agent/user_space/owner_maintenance.py
    """,
)

ROOT_LOCK = _readers(
    """
    agent/subagents/coordination.py
    agent/subagents/manager.py
    agent/subagents/services/base.py
    agent/subagents/services/persistence/run_index.py
    agent/subagents/capability_request_expiry.py
    agent/conversation/agent_activity.py
    agent/conversation/store_tasks.py
    agent/agent_core/tool_model_generation.py
    agent/agent_core/tool_ir_history.py
    agent/capability/method_carry.py
    agent/capability/package_selection_runtime.py
    agent/capability/subagent_package_entries.py
    agent/user_space/owner_maintenance.py
    """,
)

BUNDLE = _readers(
    """
    agent/user_space/context_bundle.py
    agent/user_space/context_bundle_artifacts.py
    agent/user_space/context_bundle_tool_manifest.py
    agent/user_space/context_bundle_contracts.py
    agent/agent_core/_finalization_service.py
    agent/agent_core/finalization_compact_auto.py
    agent/agent_core/runtime/loop_support.py
    agent/memory_archive/compact_context_bundle.py
    agent/memory_archive/compact_apply/__init__.py
    agent/memory_archive/compact_continue_packet.py
    agent/memory_archive/compact_auto.py
    agent/memory_archive/compact_state.py
    agent/memory_archive/compact_resume/handoff.py
    agent/memory_archive/compact_resume/io.py
    agent/memory_archive/compact_resume/__init__.py
    agent/memory_store/retention_scan.py
    agent/memory_store/retention_apply.py
    agent/user_space/home_retention.py
    cli/context_bundle_commands.py
    cli/memory_compact_commands.py
    agent/agent_core/orchestration/create_read_scope.py
    agent/subagents/context_bundle_refs.py
    """,
)

FACT = _readers(
    """
    agent/memory_archive/runtime_fact_source.py
    agent/run_intent.py
    agent/run_intent_index.py
    agent/memory_archive/compact_work_state/sources.py
    agent/memory_archive/compact_tool_output_refs.py
    agent/memory_archive/tool_output_retention.py
    agent/agent_core/runtime/live_archive.py
    agent/agent_core/_finalization_service.py
    agent/agent_core/runtime/loop_support.py
    agent/agent_core/tool_call_archive_record.py
    cli/memory_fact_commands.py
    agent/memory_archive/compact_resume/completion.py
    agent/memory_archive/tool_output_externalizer.py
    agent/agent_core/tool_context/reducer.py
    agent/tooling/user_config_tool.py
    agent/tooling/shell.py
    agent/memory_archive/compact_work_state/run_intent_sources.py
    """,
)

RECEIPT = _readers(
    """
    agent/gateway_parts/paths.py
    agent/gateway_parts/io.py
    agent/gateway_parts/durable_commit.py
    agent/gateway_parts/recovery.py
    agent/gateway_parts/recovery_pending_index.py
    agent/gateway_parts/request_worker.py
    agent/gateway_parts/request_owner_binding.py
    agent/gateway_parts/request_binding.py
    agent/gateway_parts/control_service.py
    agent/gateway_parts/control_operation_service.py
    agent/gateway_parts/closing_deadline.py
    agent/gateway_parts/response_renderer.py
    agent/gateway_parts/input_delivery_service.py
    agent/gateway_parts/input_turn_retention.py
    agent/gateway_parts/gateway_history_restore.py
    agent/gateway_parts/http_handlers.py
    agent/gateway_parts/http_service.py
    agent/gateway_parts/inbox_fairness.py
    agent/gateway_parts/lease_service.py
    agent/gateway_parts/owner_retention.py
    agent/gateway_parts/progress_reader.py
    agent/gateway_parts/queue_service.py
    agent/gateway_parts/queued_steer_expiry.py
    agent/gateway_parts/request_audit_records.py
    agent/gateway_parts/request_continuation.py
    agent/gateway_parts/runtime_file_retention.py
    agent/gateway_parts/stop_convergence.py
    agent/gateway_parts/status_rendering.py
    agent/gateway_parts/stream_events.py
    agent/gateway_parts/request_client.py
    agent/gateway_parts/request_http_client.py
    agent/gateway_parts/request_history.py
    agent/gateway_parts/terminal_closeout_intent.py
    agent/gateway_parts/terminal_closeout_due.py
    agent/gateway_parts/turn_recovery_control.py
    agent/gateway_parts/stream_writer.py
    agent/gateway_parts/request_event_routes.py
    agent/gateway_parts/status_projection.py
    agent/gateway_parts/session_control.py
    cli/chat_parts/gateway_client.py
    cli/chat_parts/plain_handlers.py
    cli/gateway_client.py
    cli/local_doctor.py
    cli/local_status_snapshot.py
    cli/gateway_loops.py
    cli/prepare_runtime_db_rollback.py
    """,
)

THREAD = _readers(
    """
    agent/conversation/store_threads.py
    agent/conversation/store_claims.py
    agent/conversation/thread_read_index.py
    agent/conversation/history_seed.py
    agent/conversation/store_layout.py
    agent/conversation/store_tasks.py
    agent/conversation/store_guidance_ledger.py
    agent/conversation/store_ledger_retention.py
    agent/conversation/session_list_index.py
    agent/gateway_parts/conversation_status_view.py
    agent/gateway_parts/request_history.py
    agent/gateway_parts/history_ledger.py
    agent/gateway_parts/owner_conversation_store.py
    agent/memory_store/retention_scan.py
    agent/memory_store/retention_apply.py
    cli/local_status_snapshot.py
    """,
)

MESSAGE = _readers(
    """
    agent/conversation/store_messages.py
    agent/conversation/message_scan.py
    agent/conversation/message_stream.py
    agent/conversation/message_replay.py
    agent/conversation/transcript_position_index.py
    agent/conversation/history_page.py
    agent/conversation/history_index.py
    agent/conversation/history_seed.py
    agent/conversation/store_layout.py
    agent/conversation/store_ledger_retention.py
    agent/gateway_parts/conversation_status_view.py
    agent/gateway_parts/request_history.py
    agent/gateway_parts/history_ledger.py
    agent/gateway_parts/owner_conversation_store.py
    agent/memory_store/retention_scan.py
    agent/memory_store/retention_apply.py
    cli/local_status_snapshot.py
    """,
)

USAGE = _readers(
    """
    agent/conversation/store_usage.py
    agent/conversation/usage_index.py
    agent/conversation/usage_sources.py
    agent/conversation/owner_usage_index.py
    agent/conversation/history_page.py
    agent/conversation/store_layout.py
    agent/gateway_parts/conversation_status_view.py
    agent/gateway_parts/request_history.py
    agent/gateway_parts/history_ledger.py
    agent/gateway_parts/owner_conversation_store.py
    agent/memory_store/retention_scan.py
    agent/memory_store/retention_apply.py
    cli/local_status_snapshot.py
    """,
)

PERSONA = _readers(
    """
    agent/conversation/store_threads.py
    agent/conversation/store_layout.py
    agent/prompting_parts/thread_persona.py
    agent/gateway_parts/owner_conversation_store.py
    agent/memory_store/retention_scan.py
    agent/memory_store/retention_apply.py
    cli/local_status_snapshot.py
    """,
)

RUN_WORKSPACE = _readers(
    """
    agent/user_space/run_workspace.py
    agent/user_space/home_runtime_query.py
    agent/user_space/home_index_rebuild.py
    agent/conversation/store_tasks.py
    agent/conversation/runtime.py
    agent/agent_core/run_task_workspace_writer.py
    agent/memory_archive/task_workspace/__init__.py
    agent/memory_archive/query/query_logic.py
    agent/memory_store/retention_scan.py
    agent/memory_store/retention_apply.py
    cli/resume_loop.py
    cli/home_runtime_commands.py
    """,
)

RUN_TOOL_OUTPUT = _readers(
    """
    agent/memory_archive/tool_output_externalizer.py
    agent/memory_archive/artifact/reader.py
    agent/agent_core/tool_loop/display_archive.py
    agent/agent_core/run_task_workspace_writer.py
    agent/memory_archive/compact_tool_output_refs.py
    agent/memory_archive/tool_output_retention.py
    agent/memory_store/retention_scan.py
    agent/memory_store/retention_apply.py
    """,
)

RUN_WAKE = _readers(
    """
    agent/conversation/store_wake_publication.py
    agent/conversation/store_wakes.py
    agent/conversation/store_wake_attempts.py
    agent/conversation/store_layout.py
    agent/conversation/store_ledger_retention.py
    agent/conversation/ledger_gc.py
    agent/owner_wake_discovery.py
    agent/scheduler/dispatch.py
    agent/scheduler/service.py
    agent/gateway_parts/background_resource_report.py
    agent/gateway_parts/io.py
    """,
)

RUN_TASK = _readers(
    """
    agent/conversation/store_tasks.py
    agent/conversation/task_history.py
    agent/scheduler/service.py
    agent/gateway_parts/control_service.py
    agent/gateway_parts/background_resource_report.py
    agent/memory_store/retention_scan.py
    agent/memory_store/retention_apply.py
    """,
)

RUN_HISTORY = _readers(
    """
    agent/conversation/task_history.py
    agent/conversation/store_tasks.py
    agent/conversation/ledger_gc.py
    agent/gateway_parts/control_service.py
    agent/memory_store/retention_scan.py
    agent/memory_store/retention_apply.py
    """,
)

RUN_SCHEDULER = _readers(
    """
    agent/scheduler/repository.py
    agent/scheduler/tool.py
    agent/scheduler/history_archive.py
    agent/scheduler/history_index.py
    agent/gateway_parts/schedule_control.py
    cli/gateway_loops.py
    """,
)

RUN_TELEMETRY = _readers(
    """
    agent/observability/task_call_inspector.py
    agent/observability/task_call_retention.py
    agent/observability/telemetry_ledger.py
    """,
)

RUN_LEGACY_WORKFLOW = _readers(
    """
    agent/workflows/run_artifacts.py
    """,
    intranet="""
    agent/workflows/run_store.py
    agent/workflows/engine.py
    agent/conversation/workflow_artifact_observation.py
    agent/gateway_parts/background_resource_report.py
    """,
)

RUN_OUTBOUND = _readers(
    """
    agent/conversation/outbound_message_index.py
    agent/conversation/background_delivery.py
    """,
)
