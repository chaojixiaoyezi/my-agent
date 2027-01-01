"""composition root for SimpleAgent runtime, tools, memory, gateway, and subagents."""

# 普通构造必须先用原Home/owner私有初始化，再创建请求工作区；不修复已有权限，也不让W补目录。
# LLM: core.py 只装配 SimpleAgent 的当前主链；拆出的私有 helper 必须由所属
# 模块直接导入，不保留无人消费的旧 re-export；来源 resolver/schema 成对绑定，显式派工后端注入也须隔离到线程。
# LLM: 记忆真实构造叶与嵌入工厂已纯提取；本模块保原字段赋值顺序、startup快照和curator后半段，不能借此接冷HTTP。
# LLM: 普通 MCP 的管理员全盘免确认只在 registry 每调用读取原 owner 模式并核当前有效边界，不从配置字符串独自签权。
# 模块用途: 装配当前owner的模型、工具、记忆、会话及统一compact根、单向推送宿主；不从模型参数恢复节点凭据或来源权限。

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path

from .agent_core.capability_request_tool import CapabilityRequestTool
from .agent_core.models import AgentRunResult
from .agent_core.orchestration.dispatch.mixin import SimpleAgentDispatchMixin
from .agent_core.orchestration.tools.create_session_task import CreateSessionTaskTool
from .agent_core.orchestration.tools.list_owner_sessions import (
    ListOwnerSessionsTool,
    list_owner_sessions_tool_visible,
)
from .agent_core.orchestration.tools.send_session_message import SendSessionMessageTool
from .agent_core.orchestration.tools.session_task_control import (
    CancelSessionTaskTool,
    GetSessionTaskTool,
)
from .agent_core.orchestration_tools import (
    CODING_SUBAGENT_TOOLS,
    READ_ONLY_SUBAGENT_TOOLS,
    CancelSubagentsTool,
    CreateSubagentsTool,
    ListAgentsTool,
    ListPendingRequestsTool,
    ManageHandoffBoardTool,
    RequirementProvenanceTool,
    ResolveCapabilityRequestsTool,
)
from .agent_core.parameters import (
    ONE_SHOT_TOOL_NAMES,
)
from .agent_core.planner_service import (
    PARENT_PLANNER_READ_TOOLS,
)
from .agent_core.runtime.guidance_tool import SendGuidanceTool
from .agent_core.runtime.owner_roots import runtime_owner_root
from .agent_core.runtime.record_lesson_tool import RecordLessonTool
from .agent_core.runtime_mixin import SimpleAgentRuntimeMixin
from .agent_core.subagent_mixin import SimpleAgentSubagentMixin
from .agent_core.task_progress_tool import TaskProgressTool
from .agent_core.tool_runtime_ledger import _attach_owner_network_scope
from .attempt.sandbox import sandbox_hides_host_paths
from .backends import get_backend
from .capability import CapabilityRouter, from_tool_model_spec
from .capability.channel_message_tool import SendMessageTool
from .capability.config import CapabilityConfig
from .capability.memory_search_tool import MemorySearchTool
from .capability.memory_tool import RememberTool
from .capability.model_profile_tool import ManageModelsTool
from .capability.notify_people_tool import NotifyPeopleTool
from .capability.persona_tool import UpdatePersonaTool
from .capability.runtime_config_reload import (
    capability_config_for_agent,
    default_capability_config_path,
)
from .capability.session_search_tool import SessionSearchTool
from .capability.skill_learning import (
    SkillLearningRuntime,
    SkillLearningService,
    SkillLearningSettings,
)
from .capability.skill_learning_store import SkillLearningStore
from .capability.skill_proposals import SkillProposalService
from .capability.skill_search_tool import SkillSearchTool
from .capability.skill_service import SkillsService
from .capability.task_references import (
    scope_main_task_references,
    task_skill_references,
)
from .collaboration import CollaborationStore
from .common.step_looks import file_look, step_real_path
from .common.step_looks import workspace_roots as _normalized_workspace_roots
from .contracts.model_call_ledger import ModelCallLedger
from .conversation import ConversationStore
from .conversation.authority import CONVERSATION_REQUEST_ID_ATTR
from .conversation.goal_tools import CreateGoalTool, GetGoalTool, UpdateGoalTool
from .conversation.named_work import StopNamedWorkTool
from .conversation.session_messaging import (
    session_messaging_tool_visible,
    session_task_tool_visible,
)
from .conversation.task_follow_up import task_follow_up_facts
from .delivery import (
    DeliveryService,
    RuntimeHealthProvider,
    build_default_channel_registry,
)
from .extensions import load_extension_registry
from .gateway_parts.channel_health import adapter_runtime_health
from .io.sqlite_pool import nonblocking_sqlite_checkout
from .memory_archive.artifact.read_modes import ARTIFACT_DEFAULT_READ_CHARS
from .memory_archive.control_plane import query_tool_output_refs_for_runs
from .memory_store.curator import (
    MemoryCuratorDependencies,
    MemoryCuratorIdentity,
    MemoryCuratorService,
)
from .memory_store.curator_formal import FormalMemorySource
from .memory_store.curator_inputs import CuratorToolReferenceSource
from .memory_store.curator_models import MemoryCuratorConfig
from .memory_store.curator_run_log import CuratorRunLog
from .memory_store.curator_state import MemoryCuratorStateStore
from .memory_store.daily import DailyMemoryStore
from .memory_store.learning_exclusions import (
    curator_learning_exclusions,
    curator_learning_exclusions_revision,
)
from .memory_store.migration import MemoryMigrationService
from .path_access_policy import host_exclusive_paths
from .prompting_parts import PromptBuilder
from .runtime_context import ThreadLocalAgentAttribute, current_subagent_run_id
from .runtime_db.operation_store_selector import select_operation_store
from .scheduler import SchedulerDueIndex, SchedulerRepository, SchedulerService, ScheduleTool
from .scheduler.active_run_closeout import SchedulerFollowUpPolicy, waiting_grace_seconds
from .scheduler.repository import SchedulerStateError
from .settings import AgentConfig
from .settings.defaults import config_value_or_default, owner_agent_slot_count
from .settings.model_scope import ModelScopedAttribute
from .settings.runtime_guard_config import runtime_guard_policy
from .subagents.manager import SubAgentManager
from .tooling.admin_controls_tool import AdminControlsTool
from .tooling.audit_records_tool import AuditRecordsTool
from .tooling.computer_use_profile import (
    ComputerUseTier,
    computer_use_mcp_servers,
    with_computer_use_observation,
)
from .tooling.gateway_restart_tool import RestartGatewayTool
from .tooling.gateway_status import GatewayStatusTool
from .tooling.package_build_tool import PackageBuildTool
from .tooling.package_install_tool import PackageInstallTool
from .tooling.registry import ToolRegistry, ToolRegistryParams
from .tooling.skill_summarize_tool import SkillSummarizeTool
from .tooling.user_config_tool import UserConfigTool
from .user_space.approval_mode import is_permission_admin, permission_config
from .user_space.home_indexes import register_owner_ref
from .user_space.home_layout import MyAgentHomePaths, ensure_my_agent_home, home_paths
from .user_space.home_root import ConfiguredHomeSnapshot, configured_home_root
from .user_space.owner_access import (
    is_local_admin_owner,
    owner_hidden_host_roots,
    resolve_owner_scope_and_access,
)
from .user_space.owner_policy import (
    fixed_owner_disabled_tools,
    owner_policy_for_new_work,
    resolve_effective_owner_policy,
)
from .user_space.owner_quota import OwnerQuotaEnforcer, OwnerQuotaUnavailable
from .user_space.owner_resolver import (
    ensure_owner_home,
    home_paths_with_owner,
    owner_identity_from_config,
    resolve_owner_home,
)
from .user_space.runtime_paths import (
    apply_runtime_paths_to_config,
    resolve_runtime_paths_for_agent,
)


# LLM: 模型端点环境事实(R13c 实锤:任务里需要 LLM 子调用〔翻译/摘要〕时,
#   模型知道 AGENT_API_KEY 在环境里,却不知道配套端点——把多家第三方服务商
#   端点猜了个遍全 401,最后写了"声称产物存在"的清单提前交付。把本代理自用的
#   api_base/model_name 以 AGENT_API_BASE/AGENT_MODEL_NAME 暴露进进程环境,
#   run_command 子进程自然继承,脚本可用同一套凭据+端点完成 LLM 子调用。
#   setdefault 保留宿主显式端点；自管凭据来源由 spawn 前擦洗，不承诺把宿主密钥交给脚本。
# 函数用途: 让"帮手脚本也能调到模型"不再靠猜端点。
def _export_model_endpoint_env(config) -> None:
    api_base = str(getattr(config, "api_base", "") or "").strip()
    model_name = str(getattr(config, "model_name", "") or "").strip()
    if api_base:
        os.environ.setdefault("AGENT_API_BASE", api_base)
    if model_name:
        os.environ.setdefault("AGENT_MODEL_NAME", model_name)


# LLM: 档案与整组连接只由原设置解析器给出（按该 owner 自己的模型目录，含管理员共享），再走唯一后端工厂，不创建第二 Agent。
#   指定档案只对能解析到它的 owner 生效；解析不到时返回未配置后端、本次不整理（不退回 owner 默认模型），
#   只在建实例时记一条 info 日志；运行记录里的 curator_profile_unavailable_fallback:<原因> 由路由器每次运行写。
# 函数用途: 为无工具后台策展构造独立非流式模型适配器，并返回解析后的 provider/model 标识。
def _build_memory_curator_backend(
    agent: object,
    config: AgentConfig,
    curator_config: MemoryCuratorConfig,
) -> tuple[object, str, str]:
    from .settings.curator_profile import effective_auxiliary_model_profile

    auxiliary = (
        str(getattr(curator_config, "model_profile", "") or "").strip()
        or effective_auxiliary_model_profile(config)
        or effective_auxiliary_model_profile(getattr(agent, "config", None))
    )
    backend, provider, model, fallback = _curator_backend(agent, auxiliary)
    if fallback:
        logging.getLogger(__name__).info("记忆整理指定档案在本用户不可用，原因=%s，本次不整理。", fallback)
    return backend, provider, model


# LLM: 统一后台辅助模型：空值直接返回UnconfiguredBackend，指定档案无法解析也直接返回UnconfiguredBackend，零回退。
# 函数用途: 按指定档案建一个无工具非流式后端；未配置或不可用时返回未配置后端。
def _curator_backend(agent: object, profile_id: str) -> tuple[object, str, str, str]:
    return _curator_binding(agent, profile_id)[:4]


def _curator_binding(agent, profile_id):
    from .backends.base import UnconfiguredBackend
    from .backends.errors import ModelNotConfiguredError
    from .settings.curator_profile import curator_model_config
    from .settings.model_scope import provider_availability_key

    if not profile_id:
        exc = ModelNotConfiguredError(profile_id="", profile_reason="profile_not_configured")
        return UnconfiguredBackend(exc), "", "", "", ""
    try:
        profile_config = curator_model_config(agent, profile_id)
    except ModelNotConfiguredError as exc:
        # 档案缺失/停用是配置状态：每批路由与自学习都会走到这里，不逐次记 WARNING；原因由调用方结构化记录
        #   （建实例时一条 info、整理运行记录 curator_profile_unavailable_fallback:<原因>、/memory 状态行）。
        return UnconfiguredBackend(exc), "", "", str(exc.profile_reason or "profile_unavailable"), ""
    scoped_config = replace(profile_config, stream_enabled=False)
    provider, model = str(scoped_config.model_backend), str(scoped_config.model_name)
    return get_backend(provider, scoped_config), provider, model, "", provider_availability_key(agent, scoped_config)


# LLM: 记忆整理统一由 effective_auxiliary_model_profile 指定（留空关闭，指定时独占解析），绝不退回或按会话路由。
#   每批现读档案：常驻 owner 运行中把 A 换成 B 或清空，下一批就按新值走，不用重启。每批先解析生效档案的目录代次
#   （selected 跟随当前默认项），生效档案与代次都没变才复用缓存的后端（单槽，只缓存建成功的）；档案停用、不存在、
#   目录读不了或代次未知时清掉旧后端、按本次解析返回原拒绝原因，用户修好档案后下一批就能用。锁只护单槽交换。
# 函数用途: 为后台记忆整理构造“会话 → 模型”的路由器，统一指向后台辅助模型。
def _curator_model_router(agent: object, config: AgentConfig, curator_config: MemoryCuratorConfig):
    import threading

    from .memory_store.curator_models import CuratorModelRoute, CuratorModelRouting
    from .settings.curator_profile import curator_profile_generation

    cache: dict[object, tuple[object, str, str, str]] = {}
    lock = threading.Lock()

    def route(thread_ids: tuple[str, ...]) -> CuratorModelRouting:
        auxiliary = _live_curator_profile(agent, config, curator_config)
        if not auxiliary:
            backend, _provider, _model, _fallback = _curator_backend(agent, "")
            return CuratorModelRouting(CuratorModelRoute("", backend, "", "", is_default=True))
        generation = curator_profile_generation(agent, auxiliary)
        with lock:
            cached = cache.get(generation) if generation is not None else None
            if cached is None:
                cache.clear()
        if cached is None:
            backend, provider, model, fallback, key = _curator_binding(agent, auxiliary)
            if fallback or getattr(backend, "name", "") == "unconfigured":
                warnings = (f"curator_profile_unavailable_fallback:{fallback}",) if fallback else ()
                return CuratorModelRouting(CuratorModelRoute(auxiliary, backend, provider, model, is_default=True),
                                           warnings=warnings)
            cached = (backend, provider, model, key)
            if generation is not None:
                with lock:
                    cache.clear()
                    cache[generation] = cached
        backend, provider, model, key = cached
        return CuratorModelRouting(CuratorModelRoute(auxiliary, backend, provider, model, is_default=True,
                                                     availability_key=key))

    return route


# LLM: 第一个带档案字段或配置路径的实时配置对象说了算（先 agent.config，再组合根传入的 config），它给出空串就是关闭，
#   不再退回启动时的整理配置；两者都没有时才用启动时的 curator_config.model_profile。
# 函数用途: 读出这一批记忆整理要用的后台辅助模型档案编号。
def _live_curator_profile(agent: object, config: object, curator_config: MemoryCuratorConfig) -> str:
    from .settings.curator_profile import effective_auxiliary_model_profile

    for cfg in (getattr(agent, "config", None), config):
        if cfg is not None and (hasattr(cfg, "memory_curator_model_profile")
                                or str(getattr(cfg, "config_path", "") or "").strip()):
            return effective_auxiliary_model_profile(cfg)
    return str(getattr(curator_config, "model_profile", "") or "").strip()


class _CuratorAuditReferences(CuratorToolReferenceSource):
    # 函数用途: 在通用读取器将事件归并成运行编号之前，给本批查询绑定任务与时间。
    def read(self, audit_events, *, limit_per_run):
        tasks = {(event.task_id, event.created_at) for event in audit_events
                 if event.run_id and event.tool_call_id and event.task_id}
        missing = set()

        # 函数用途: 分开传递定位缺口与可解码的记录，避免一条未定位让整批有效引用被丢弃。
        def query(root, run_ids, limit):
            result = self.query(root, run_ids, limit, tasks=tasks)
            if result.get("error_code") != "TOOL_INDEX_LOCATION_INCOMPLETE":
                return result
            missing.update(result["unlocated_task_ids"])
            return {"ok": True, "tool_outputs_by_run": result["tool_outputs_by_run"]}

        source = CuratorToolReferenceSource(self.owner_root, query)
        refs, errors = source.read(audit_events, limit_per_run=limit_per_run)
        unresolved = {(event.task_id, event.run_id) for event in audit_events
                      if event.task_id in missing and event.run_id and event.tool_call_id
                      and (event.run_id, event.tool_call_id) not in refs}
        errors.extend({"context": "memory_curator.tool_reference_read", "error_type": "TaskLocationIncomplete",
                       "error_code": "TOOL_INDEX_LOCATION_INCOMPLETE", "task_id": task_id, "run_id": run_id}
                      for task_id, run_id in sorted(unresolved))
        return refs, errors


# 函数用途: 只查询审计事件指向的任务和本户公共索引，缺少任务身份时也不枚举历史。
def _query_curator_tool_references(
    owner_root: Path,
    run_ids: tuple[str, ...],
    limit: int,
    *,
    tasks=(),
    conversation_root=None,
) -> dict[str, object]:
    return query_tool_output_refs_for_runs(owner_root, run_ids=run_ids, limit_per_run=limit, tasks=tasks,
                                           conversation_root=conversation_root)


# LLM: 候选、正式记忆和人格从规范owner路径只装配一次；AGENTS来源共用同一实例，不覆盖主线Skill与媒体能力。
#   同一时刻记下默认对话模型主机快照（agent.embedding_chat_host_snapshot，只读目录），供 my-agent 自配向量模型比对。
# 函数用途: 分阶段委托真实记忆构造叶，并在原时点记录聊天快照、接原AGENTS来源。
# LLM: 后面每一步都先看一眼这个库里的记录；看的人只读，碰到坏库修不了，这个人就一直起不来。
#   打开仓库会当场抢救坏库：读得出的都留下，坏的那份另存，不重做坏掉以前的事。
# 函数用途: 建这个人的助手之前，先把他的库打开一次。
def _open_person_database(agent: SimpleAgent) -> None:
    from .runtime_db.execution_mode import ExecutionMode, resolve_execution_mode
    from .runtime_db.repository import RuntimeRepository
    from .runtime_db.schema import runtime_db_path

    home = agent.home_paths.owner_home_dir
    explicit = str(getattr(agent.config, "execution_mode", "") or "")  # absent: 没写执行方式的配置按有没有用户目录推断，与子代理管理器一致
    if resolve_execution_mode(explicit, has_home_dir=bool(home)) is ExecutionMode.MANAGED:
        RuntimeRepository(runtime_db_path(home))


def _wire_memory_authorities(
    agent: object,
    config: AgentConfig,
    paths: dict[str, object],
) -> None:
    from .memory_store.owner_resources import (
        build_owner_candidates,
        build_owner_local_store,
        build_owner_long_term,
        build_owner_persona,
    )

    agent.local_store = build_owner_local_store(
        config, agent.runtime_path_resolution, owner_home_dir=agent.home_paths.owner_home_dir,
    )
    agent.memory_candidates = build_owner_candidates(agent.home_paths, agent.owner_quota)
    semantic_status: dict[str, str] = {}
    embedder, vector_identity = _memory_semantic_channel(agent, semantic_status)
    from .settings.embedding_selection import remember_startup_chat_host

    # 原聊天主机快照必须仍在semantic之后、JsonlMemory之前，不随factory返回而延后。
    remember_startup_chat_host(agent)
    agent.memory = build_owner_long_term(agent.home_paths, paths, agent.owner_quota,
        local_store=agent.local_store, candidates=agent.memory_candidates, embedder=embedder,
        semantic_status=semantic_status, vector_identity=vector_identity)
    agent.persona_repository = build_owner_persona(agent.home_paths, agent.owner_quota)
    from .capability.agents_source_host import build_agents_source_repository

    agent.agents_source_repository = build_agents_source_repository(agent)
    agent.persona_repository.agents_source = agent.agents_source_repository


# LLM: 复用原 owner 仓库并注入仅返回临时建议的决策 callback；Curator 无模型工具权限，不创建第二 Agent 或配置库。
#   末尾按 enable_self_learning 挂上自动总结 Skill 服务（agent.skill_learning，关闭时为 None），与 Curator 共用 backend。
# 函数用途: 委托真实lesson/HOT/Promotion构造后，原地接通curator与自动总结Skill。
def _wire_memory_curator(agent: object, config: AgentConfig) -> None:
    from .conversation.background_supply_backoff import curator_available
    from .memory_store.daily_index import DailyEventIndex
    from .memory_store.decision_curator import annotate_curator_batch
    from .memory_store.owner_resources import (
        OwnerMemoryResources,
        build_owner_hot,
        build_owner_lessons,
        build_owner_memory_promotion,
    )

    agent.memory_lessons = build_owner_lessons(agent.home_paths)
    agent.memory_hot = build_owner_hot(agent.home_paths)
    agent.memory_promotion = build_owner_memory_promotion(config, agent.home_paths,
        OwnerMemoryResources(agent.local_store, agent.memory_candidates, agent.memory, agent.persona_repository),
        conversation_store=agent.conversation_store, lessons=agent.memory_lessons, hot=agent.memory_hot,
        skill_carrier_enqueue=lambda items: agent._skill_learning_service.enqueue_lesson_candidates(items),
    )
    curator_config = MemoryCuratorConfig.from_agent_config(config)
    backend, provider, model = _build_memory_curator_backend(agent, config, curator_config)
    daily_store = DailyMemoryStore(
        agent.home_paths.owner_memory_daily_dir,
        quota_enforcer=agent.owner_quota,
    )
    state_store = MemoryCuratorStateStore(
        agent.home_paths.owner_memory_curator_state_json
    )
    run_log = CuratorRunLog(agent.home_paths.owner_memory_curator_runs_dir)
    agent.memory_curator = MemoryCuratorService(
        config=curator_config,
        dependencies=MemoryCuratorDependencies(
            backend=backend,
            model_router=_curator_model_router(agent, config, curator_config),
            provider_ready=lambda now: curator_available(agent, now=now),
            conversation_store=agent.conversation_store,
            annotate_batch=lambda batch, run_id, deadline: annotate_curator_batch(
                agent, batch, run_id, max_input_chars=curator_config.max_input_chars, caller_deadline=deadline,
            ),
            audit_dir=agent.home_paths.owner_audit_dir,
            state_store=state_store,
            daily_store=daily_store,
            candidate_service=agent.memory_candidates,
            run_log=run_log,
            identity=MemoryCuratorIdentity(
                provider=provider,
                model=model,
                owner_id=str(agent.home_paths.owner_id or "local/main"),
                timezone_name=str(getattr(config, "timezone", "") or ""),
            ),
            formal_memory_source=FormalMemorySource(
                agent.memory,
                agent.memory_lessons,
                agent.memory_hot,
                owner_kind=str(getattr(agent.home_paths, "owner_kind", "") or ""),
            ),
            tool_reference_source=_CuratorAuditReferences(
                agent.home_paths.owner_home_dir,
                query=partial(_query_curator_tool_references, conversation_root=agent.conversation_store.storage.root),
            ),
            promotion_callback=lambda candidate_id: agent.memory_promotion.promote(
                candidate_id,
                automatic=True,
            ),
            # 成批晋升优先：同一批候选只做两次候选账本落盘与一次向量快照，逐条回调仅保留给旧显式调用方。
            promotion_batch_callback=lambda batch: agent.memory_promotion.promote_batch(
                batch,
                reviewer="memory-promotion-service",
                automatic=True,
                confirmed=False,
            ),
            # 学习排除名单：名单会话的消息不进入提炼、既有候选不自动晋升；名单不可读时
            # curator 侧 fail-closed（本轮不收集消息、不补晋升），修复后从原游标重放。
            learning_exclusions=lambda: curator_learning_exclusions(agent.home_paths),
            # 名单修订号：提交前记录「判定基于哪一版名单」，随运行警告进审计。
            learning_exclusions_revision=lambda: curator_learning_exclusions_revision(agent.home_paths),
            # 升级自愈:curator 每次持 lease 执行前自动应用 v2 迁移(幂等),旧数据不再能瘫痪提炼。
            migration_service=MemoryMigrationService(
                home_paths=agent.home_paths,
                candidates=agent.memory_candidates,
                long_term=agent.memory,
                daily=daily_store,
                lessons=agent.memory_lessons,
                legacy_workspace_roots=tuple(
                    root
                    for root in (
                        getattr(agent, "effective_workspace_roots", ())
                        or getattr(agent, "workspace_roots", ())
                        or ()
                    )
                    if root
                ),
            ),
            persona=agent.persona_repository,
            config_provider=lambda: _live_agent_config(agent, config),
            # Daily 经历检索投影：与 session_search 同一本地检索库；没有本地库时不写投影。
            daily_index=(
                DailyEventIndex(agent.local_store, agent.home_paths.owner_memory_daily_dir)
                if getattr(agent, "local_store", None) is not None
                else None
            ),
        ),
    )
    agent._skill_learning_service = _skill_learning_service(agent, config)


_MISSING_SKILL_LEARNING = object()


# LLM: 按 config_path 热刷新实时开关（仅当配置文件真实存在），异常时不阻断已有内存配置读取。
# 函数用途: 实时获取代理当前有效配置对象，确保热开关与周期参数无需重启即刻生效。
def _live_agent_config(agent: object, fallback: AgentConfig) -> AgentConfig:
    cfg = getattr(agent, "config", fallback) or fallback
    raw_path = getattr(cfg, "config_path", None)
    if raw_path is not None and str(raw_path).strip():
        try:
            from .settings.live_switches import refresh_step_config

            path = Path(raw_path).expanduser()
            return file_look(path, (_live_agent_config, id(cfg)), lambda: refresh_step_config(cfg, path))
        except (OSError, ValueError, RuntimeError) as error:  # keep: LIVE_CONFIG_REFRESH_FAILED 保留已应用的配置。
            logging.getLogger(__name__).warning("LIVE_CONFIG_REFRESH_FAILED path=%s type=%s", raw_path, type(error).__name__)
    return cfg


# LLM: 始终惰性构造无副作用的 SkillLearningService（不创建目录/文件），并挂载实时 config_provider 与
#   延迟检查 ExecutionMode 的 usage_runtime_provider；是否暴露由 SimpleAgent.skill_learning 属性按实时开关决定。
# 函数用途: 为当前 owner 惰性构造并绑定自学习 Skill 服务，与 Curator 共用辅助模型。
def _skill_learning_service(agent: object, config: AgentConfig) -> SkillLearningService:
    from .capability.skill_learning_protection import learning_protection_for_agent
    from .runtime_db.execution_mode import ExecutionMode, resolve_execution_mode
    from .settings.curator_profile import effective_auxiliary_model_profile

    def resolve_backend():
        live_cfg = _live_agent_config(agent, config)
        prof = effective_auxiliary_model_profile(live_cfg)
        if not prof:
            return None
        backend, _, _, fallback = _curator_backend(agent, prof)
        if getattr(backend, "name", "") == "unconfigured" or fallback:
            return None
        return backend

    def resolve_usage_runtime():
        subagents = getattr(agent, "subagents", None)
        mode = getattr(subagents, "execution_mode", None)
        if mode is None:
            raw_mode = str(getattr(_live_agent_config(agent, config), "execution_mode", "") or "").strip()
            has_home = bool(getattr(getattr(agent, "home_paths", None), "owner_home_dir", ""))
            mode = resolve_execution_mode(raw_mode, has_home_dir=has_home)
        elif isinstance(mode, str):
            has_home = bool(getattr(getattr(agent, "home_paths", None), "owner_home_dir", ""))
            mode = resolve_execution_mode(mode.strip(), has_home_dir=has_home)
        if mode is ExecutionMode.LOCAL_UNMANAGED:
            return None
        return getattr(subagents, "runtime_db", None)

    # 正常 owner 只用实时解析器：关闭后台辅助模型后不能退回启动时的整理后端；显式传入 backend 的独立构造不受影响。
    return SkillLearningService(
        SkillLearningStore.for_home(
            agent.home_paths,
            usage_runtime_provider=resolve_usage_runtime,
        ),
        SkillLearningSettings.from_config(config),
        SkillLearningRuntime(
            backend=None,
            snapshot_provider=lambda: agent.skills_service.snapshot_for(),
            guard_config=config,
            owner_id=str(agent.home_paths.owner_id or "local/main"),
            protection_provider=lambda: learning_protection_for_agent(agent),
            lesson_provider=lambda: SkillProposalService(
                agent.home_paths,
                config=_live_agent_config(agent, config),
            ),
            deployment_root=agent.home_paths.root,
            task_completion_host=agent,
            backend_provider=resolve_backend,
            config_provider=lambda: _live_agent_config(agent, config),
            usage_runtime_provider=resolve_usage_runtime,
        ),
    )


# LLM: 模型与权限依赖按执行作用域覆盖；W构造先核原冻结身份，子代理后端按线程隔离，存储/owner/F4仍原权威。
# 类用途: 组装主代理，让同用户切模型、权限或并发派工不会覆盖其它会话的运行依赖。
class SimpleAgent(
    SimpleAgentRuntimeMixin,
    SimpleAgentSubagentMixin,
    SimpleAgentDispatchMixin,
):
    """wires config, memory, prompts, backend, tools, and subagent manager into one agent runtime.

    这是用户和 CLI 看到的主代理对象。
    它自己只做依赖组装；具体怎么聊天、怎么跑子代理和怎么由系统调度，已经分别交给 mixin 文件。
    """

    # 同一 owner 的 agent 会被多个 Gateway/后台 worker 复用；这些运行中字段必须按线程隔离，
    # 否则普通聊天会读到后台任务的 task/workspace，或两个会话互相覆盖工具上下文。
    _current_user_prompt = ThreadLocalAgentAttribute("_current_user_prompt")
    _current_run_params = ThreadLocalAgentAttribute("_current_run_params")
    _current_run_task_workspace = ThreadLocalAgentAttribute("_current_run_task_workspace")
    _current_tool_loop_params = ThreadLocalAgentAttribute("_current_tool_loop_params")
    _current_skill_snapshot = ThreadLocalAgentAttribute("_current_skill_snapshot")
    _subagent_worker_backend_override = ThreadLocalAgentAttribute("_subagent_worker_backend_override")
    config = ModelScopedAttribute("config")
    backend = ModelScopedAttribute("backend")
    prompts = ModelScopedAttribute("prompts")
    tools = ModelScopedAttribute("tools")

    # LLM: 按实时有效开关暴露自学习服务（支持 false->true->false 无重启切换），并兼容测试显式注入替换。
    # 函数用途: 读取当前有效的自学习 Skill 服务。
    @property
    def skill_learning(self) -> SkillLearningService | None:
        injected = getattr(self, "_injected_skill_learning", _MISSING_SKILL_LEARNING)
        if injected is not _MISSING_SKILL_LEARNING:
            return injected
        service = getattr(self, "_skill_learning_service", None)
        if service is None:
            return None
        cfg = _live_agent_config(self, getattr(self, "config", None))
        if not getattr(cfg, "enable_self_learning", False):
            return None
        return service

    @skill_learning.setter
    def skill_learning(self, value: SkillLearningService | None) -> None:
        self._injected_skill_learning = value

    # LLM: 保持 owner 初始化顺序；会话库显式绑定owner_compact_dir，defer仅透传实例MCP策略，默认eager、不修改配置或子worker策略；home绑定后登记弱活动源。
    # 函数用途: 按真实owner装配代理及统一冷检查点路径，可为控制面延后普通MCP连接。
    def __init__(
        self,
        config: AgentConfig,
        root: str | Path,
        workspace_roots: list[str | Path] | None = None,
        *,
        channel_runtime_health_provider: RuntimeHealthProvider | None = None,
        defer_mcp_connect: bool = True,
    ):
        """initialize all SimpleAgent collaborators and register orchestration tools.

        创建主代理时会准备本地账本、记忆、prompt 构造器、模型后端、子代理管理器和工具注册表。
        最后只注册创建、查看、发消息/纠偏、中断取消和能力裁决等用户级子代理操作。
        """
        from .gateway_parts.restart_service import (
            mark_restart_startup_phase,
            measure_restart_startup,
        )
        from .user_space import kept_files

        kept_files.declare_writable_process()
        self._skill_learning_service: SkillLearningService | None = None
        self._injected_skill_learning: object = _MISSING_SKILL_LEARNING
        config = _initialize_agent_construction(self, config, root)
        self.capability_config_path = default_capability_config_path(self.root)
        self._capability_config_runtime_snapshot = None
        self._orchestration_run_ids_seen: set[str] = set()
        self.workspace_roots = _normalized_workspace_roots(self.root, workspace_roots)

        self.home_paths = _resolve_home_paths(config)
        from .observability.concurrency_metrics import register_owner_model_activity

        # 物理owner已固定，登记只保留弱执行引用，不从全局指标猜测空闲。
        register_owner_model_activity(self)
        self.root.mkdir(parents=True, exist_ok=True)
        self.owner_policy = resolve_effective_owner_policy(self.home_paths)
        # LLM: prompt 和工具必须共享同一份结构化工作区事实。所有未获 Full Access 的
        # owner（含本地管理员）都以自己的 owner home 为唯一 workspace；进程启动 cwd
        # 不是权限来源。不要再从 self.root 各自推导。
        # 人类: 先算一次唯一工作区，避免从 /root 启动 TUI 就把 /root 误当任务目录。
        self.effective_workspace_root, self.effective_workspace_roots = _effective_workspace_scope(
            self, config
        )
        self.owner_quota = _build_owner_quota_enforcer(self)
        # LLM: Durable runtime paths must hash and resolve from the same effective workspace used
        # by prompts and tools. Using the constructor's process/root hint here creates a second
        # subagent/conversation home that CLI workers cannot find under WorkspaceOnly.
        # 人类: 子代理、会话和本地账本跟随已经裁决过的工作区，不能再偷偷使用启动目录。
        self.runtime_path_resolution = resolve_runtime_paths_for_agent(
            config, self.effective_workspace_root, self.home_paths
        )
        paths = self.runtime_path_resolution.paths
        apply_runtime_paths_to_config(config, self.runtime_path_resolution)
        with measure_restart_startup("db_open"):
            _open_person_database(self)
            _wire_memory_authorities(self, config, paths)
        self.prompts = PromptBuilder(
            config,
            self.root,
            home_paths=self.home_paths,
            workspace_root=self.effective_workspace_root,
            persona_repository=self.persona_repository,
        )
        self.skills_service = SkillsService(
            home_paths=self.home_paths,
            workspace_root=self.effective_workspace_root,
            policy_provider=lambda: resolve_effective_owner_policy(self.home_paths),
            plugin_roots=self._plugin_skill_roots,
            package_provider=self._capability_packages,
            learning_recommended_limit_provider=lambda: _live_agent_config(self, config).self_learning_recommended_limit,
            cache_entries=owner_agent_slot_count(config),
            learning_explore_percent_provider=lambda: _live_agent_config(self, config).self_learning_recommended_explore_percent,
        )
        self.capability_router = CapabilityRouter(
            config=config,
            skill_snapshot_provider=self.current_skill_snapshot,
        )
        self.prompts.capability_router = self.capability_router
        self.backend = get_backend(config.model_backend, config)
        self._default_constructed_backend = self.backend
        from .settings.thread_model_selection import default_model_profile_id

        self.conversation_store = ConversationStore(
            paths["conversation_workspace"], model_default=lambda: default_model_profile_id(self),
            compact_root=self.home_paths.owner_compact_dir, subagent_workspace=paths["subagent_workspace"],
        )
        _wire_memory_curator(self, config)
        self.collaboration_store = CollaborationStore(paths["collaboration_workspace"])
        with measure_restart_startup("index_warm"):
            self.scheduler_repository = SchedulerRepository(
                self.home_paths.owner_scheduler_dir,
                owner_provider=self.home_paths.owner_provider or "local",
                owner_kind=self.home_paths.owner_kind or "main",
                owner_id=self.home_paths.owner_id or "local/main",
                due_owner_id=str(config_value_or_default(config, "my_agent_owner_id") or "main"),
                default_timezone=str(getattr(config, "timezone", "") or ""),
                quota_enforcer=self.owner_quota,
                due_index=SchedulerDueIndex(self.home_paths.global_index_dir / "scheduler_due.sqlite3"),
                conversation_store=self.conversation_store,
            )
        try:
            with measure_restart_startup("index_warm"):
                self.scheduler_repository.migrate_monitor_aliases()
        except (SchedulerStateError, OwnerQuotaUnavailable) as exc:
            logging.getLogger(__name__).warning(
                "SCHEDULER_STARTUP_MIGRATION_DEFERRED phase=aliases error=%s code=%s",
                type(exc).__name__, getattr(exc, "error_code", "") or getattr(exc, "reason_code", "") or "-",
            )
        # 定时执行收口只凭结构化后续工作事实决定 waiting 还是结算；查询在调用时才读 subagents 等属性，宽限期从配置推出。
        from .conversation.task_run_closeout import settle_terminal_task_run
        from .scheduler.control import cancel_scheduled_task
        from .scheduler.dispatch import settle_unconfirmed_cancellation
        from .scheduler.execution_policy import schedule_execution_thread
        from .scheduler.monitor_pool import shared_monitor_pool

        self.scheduler_service = SchedulerService(
            self.scheduler_repository,
            conversation_store=self.conversation_store,
            skill_snapshot_provider=self._scheduler_skill_snapshot,
            monitor_pool=shared_monitor_pool(
                max_workers=config.background_owner_workers,
                queue_limit=max(0, config.gateway_global_inflight_limit - config.background_owner_workers),
            ),
            follow_up=_scheduler_follow_up_policy(self),
            cancellation_handler=lambda run: cancel_scheduled_task(self, self.scheduler_repository, run),
            cancel_retry_config_provider=lambda: self.config,
            cancel_settlement_handler=lambda run, **facts: settle_unconfirmed_cancellation(
                self, self.scheduler_repository, run, **facts),
            read_bytes_provider=lambda: self.config.retention_scan_slice_bytes,
            task_run_closeout=lambda task_id: settle_terminal_task_run(
                self.subagents.runtime_db, self.conversation_store, task_id=task_id),
            own_thread_provider=partial(schedule_execution_thread, self),
        )
        with measure_restart_startup("db_open"):
            self.subagents = _build_subagent_manager(self, paths)
        from .scheduler.active_run_closeout import RoundSupervision
        self.scheduler_service.round_supervision = RoundSupervision(self)
        self.memory_curator.state_store.bind_compact_repository(self.subagents.runtime_db)
        # Adapter daemon health belongs to the shared gateway process, while channel binding,
        # conversations and credentials remain owner-scoped.  A scoped agent therefore inherits
        # only this read-only health provider from its composition root; it never shares a registry
        # or a DeliveryContext with another owner.
        self._channel_runtime_health_provider = channel_runtime_health_provider or (
            lambda: adapter_runtime_health(self)
        )
        self.channel_registry = build_default_channel_registry(
            config,
            runtime_health_provider=self._channel_runtime_health_provider,
        )
        self.delivery_service = DeliveryService(self.channel_registry)
        if defer_mcp_connect:
            self.tools = _build_tool_registry(self, config, defer_mcp_connect=defer_mcp_connect)
            mark_restart_startup_phase("mcp_spawn", "deferred")
        else:
            with measure_restart_startup("mcp_spawn"):
                self.tools = _build_tool_registry(self, config, defer_mcp_connect=defer_mcp_connect)
        try:
            self.extensions = load_extension_registry(config.extension_plugins)
            self.extensions.activate_agent(self)
            _register_orchestration_tools(self)
            for spec in self.tools.specs():
                self.capability_router.register(from_tool_model_spec(spec))
        except BaseException:
            try:
                self.tools.close_mcp_clients()
            except Exception:
                logging.getLogger(__name__).warning("AGENT_MCP_CLEANUP_UNAVAILABLE", exc_info=True)
            raise

    def dispose_closed_settlement_references(self, runtime=None) -> None:
        """仅供从未外借的冷收尾实例，池已关闭本代 MCP 后调用。借用或关闭未完则保留原对象。"""
        registry = self.tools
        with registry._mcp_lifecycle_lock:
            if (registry._mcp_catalog_owner is not registry or not registry._mcp_closed.is_set()
                    or registry._mcp_borrow_count[0] or registry._mcp_view_leases
                    or registry._mcp_connecting or registry._mcp_cleaning or registry._mcp_clients):
                return
            # 已离场的调度器、回调或失败重试可以比关闭更晚释放。只拆本代私有回指；
            # 不能触碰新一代、共享监控池或常规用户实例。
            if runtime is not None and runtime.agent is self:
                runtime.agent = None
            service = self.scheduler_service
            service.skill_snapshot_provider = service.follow_up = None
            service.cancellation_handler = service.cancel_settlement_handler = None
            service.read_bytes_provider = service.task_run_closeout = service.own_thread_provider = None
            service._gateway_history_repair = None
            supervision = service.round_supervision
            if supervision.agent is self:
                supervision.agent = supervision.provider_ready_at = None
            backoff = getattr(self, "_background_supply_backoff", None)
            if backoff is not None and backoff._agent is self:
                backoff._agent = backoff._destination = None
            self.dispose_ephemeral_runtime_references()
            # 空目录仍指向自己；只有终态独占代不再接受 reopen 或门面借用。
            registry._mcp_catalog_owner = None

    def dispose_ephemeral_runtime_references(self) -> None:
        """独占 worker 退场后断开实例回指，让引用计数立即释放它。"""
        owned = vars(self)
        registry = owned.get("tools")
        if registry is None:
            return
        # 注册表自己持有 MCP 目录门面。即使已关闭 MCP，它仍会经工具、配置回调持有 agent。
        with registry._tool_catalog_lock:
            registry.tools.clear()
            registry._live_tool_gate_readers.clear()
            registry._construction_params = replace(
                registry._construction_params, remote_push_agent=None, bind_owner_tools=None, file_source_resolver=None,
                capability_provider=None, owner_policy_reader=None, network_boundary_check=None,
                mcp_servers_provider=None, self_context_provider=None, allowed_private_hosts_provider=None,
            )
        # 这些协作者内部也有环。只丢弃 agent 到它们的正向引用不能释放反向闭包。
        if cache := owned.get("_local_business_services_cache"):
            _, _, services = cache
            services.background = None
        self.subagents.owner_policy_snapshot = None
        self.capability_router._skill_snapshot_provider = None
        self.capability_router._ensure_mcp_catalog = None
        self.skills_service.plugin_roots = self.skills_service.package_provider = None
        self.skills_service.policy_provider = None
        self.skills_service.learning_recommended_limit_provider = None
        self.skills_service.learning_explore_percent_provider = None
        self.conversation_store.threads.model_default = None
        self.scheduler_service.cancel_retry_config_provider = None
        self.scheduler_repository.dispose_ephemeral_runtime_references()
        # 子任务管理器自身有环，绑定的截止时间查询会把整份调度仓库也留住。
        self.subagents.scheduled_child_deadline = None
        # 运行中还会按需创建持有本实例的服务（例如 subagent lifecycle）；一起释放正向引用。
        owned.clear()

    # LLM: 只在需要动态目录时触发实例连接；即使其他调用方已连接仍同步specs，目录登记不授予工具执行权限。
    # 函数用途: 将按需发现的工具补齐到代理自身及调用方提供的能力路由器。
    def ensure_mcp_catalog_ready(self, router: CapabilityRouter | None = None) -> None:
        ensure = getattr(getattr(self, 'tools', None), 'ensure_mcp_connected', None)
        if not callable(ensure):
            return
        ensure()
        routers = [self.capability_router]
        if router is not None and router is not self.capability_router:
            routers.append(router)
        for spec in self.tools.specs():
            card = from_tool_model_spec(spec)
            for target in routers:
                target.register(card)

    # LLM: 与插件工具注册同一 owner 解析与同一开关（enable_plugins 且 enable_tools）；只读安装表，不启动插件进程。
    # 函数用途: 给 Skill 目录提供本 owner 已启用插件自带的 Skill 目录，插件关闭时返回空。
    def _plugin_skill_roots(self):
        from .user_space.owner_resolver import OwnerIdentity

        if owner_identity_from_config(self.config) != OwnerIdentity.local_main():
            return ()
        config = self.config
        if not (getattr(config, "enable_plugins", False) and getattr(config, "enable_tools", False)):
            return ()
        from .plugin_skills import enabled_plugin_skill_roots

        return enabled_plugin_skill_roots(resolve_owner_home(self.home_paths.root, owner_identity_from_config(config)))

    # LLM: 普通插件与私有包仍守管理员/插件边界；公共内容包按独立发布许可读取，消费用户的工具/权限/额度不改变。
    # 函数用途: 合并管理员私有与已发布公共包的元数据，普通用户只得到公共内容，不启动插件进程。
    def _capability_packages(self):
        if not self.config.enable_tools:
            return ()
        from .capability.config import CapabilityConfig
        from .capability.package_provider import (
            enabled_capability_packages,
            enabled_public_capability_packages,
        )
        from .capability.runtime_config_reload import capability_config_for_agent

        owner = resolve_owner_home(self.home_paths.root, owner_identity_from_config(self.config))
        private = enabled_capability_packages(owner) if self.config.enable_plugins else ()
        config = capability_config_for_agent(self) or CapabilityConfig()
        public = enabled_public_capability_packages(owner) if config.public_capability_packages_enabled else ()
        return (*private, *public)

    # LLM: 活动轮优先使用已冻结的权限视图；无活动轮时按当前可信运行范围构造，不把包私有资源放入公开 Skill。
    # 函数用途: 供检索、派工及授权读取当前轮的公开方法与能力包快照。
    def current_skill_snapshot(self):
        """Return the immutable Skill catalog bound to this worker turn."""

        current = getattr(self, "_current_skill_snapshot", None)
        if current is not None:
            return current
        workspace = getattr(self, "_current_run_task_workspace", "") or self.effective_workspace_root
        return self.skill_snapshot_for_run_scope(workspace)

    def _scheduler_skill_snapshot(self, stable_ids):
        """检查选中的普通 Skill，发现缓存过期时才刷新当轮目录。"""
        from .capability.skill_snapshot import SkillSnapshotError

        snapshot = self.current_skill_snapshot()
        for stable_id in stable_ids:
            if snapshot.resolve(stable_id) is None:
                continue
            try:
                snapshot.read_body(stable_id)
            except SkillSnapshotError:
                workspace = getattr(self, "_current_run_task_workspace", "") or self.effective_workspace_root
                return self.skill_snapshot_for_run_scope(workspace, validate_roots=True)
        return snapshot

    # LLM: 与提示词“# Current Task Workspace”的 cwd 同一来源（_primary_workspace_root），模型按提示把普通 Skill 写在这里。
    # 函数用途: 返回本轮提示给模型的 cwd；运行任务目录与它不同时，快照也要扫描这里的 Skill。
    def _skill_primary_workspace_root(self):
        from .agent_core.run_task_workspace_writer import _primary_workspace_root

        return _primary_workspace_root(self)

    # LLM: child/scheduler 严格按摘要与激活引用裁剪；main 从原任务 pins 剔除失效包并投影诊断，不重绑或停掉无关能力。
    # 函数用途: 按唯一任务事实固定能力版本，让卸载后的主会话仍可回应并沿原任务生命周期收口。
    def skill_snapshot_for_run_scope(self, workspace_root, *, validate_roots=False):
        snapshot = self.skills_service.snapshot_for(
            workspace_root, primary_workspace_root=self._skill_primary_workspace_root(), validate_roots=validate_roots)
        run_id = current_subagent_run_id(self)
        if run_id:
            task = self.subagents.load(run_id)
            refs = task_skill_references(task)
            expected: dict[str, str] = {}
            _add_skill_snapshot_hashes(expected, refs)
            return snapshot.restricted(task.allowed_skills, expected_sha256=expected, expected_refs=refs)
        current = getattr(self, "_current_run_params", None)
        attrs = getattr(current, "task_attributes", None) if current is not None else None
        refs = attrs.get("skill_snapshot_refs") if isinstance(attrs, dict) else None
        if isinstance(refs, list) and refs:
            references: list[str] = []
            for row in refs:
                if not isinstance(row, dict):
                    continue
                stable_id = str(row.get("stable_id") or "").strip()
                name = str(row.get("name") or "").strip()
                chosen = (
                    stable_id
                    if stable_id and snapshot.resolve_reference(stable_id) is not None
                    else (name if name and snapshot.resolve_reference(name) is not None else "")
                )
                if chosen and chosen not in references:
                    references.append(chosen)
            if references:
                snapshot = snapshot.restricted(references)
        return scope_main_task_references(self, snapshot, attrs)

    # LLM: 按同步索引定位候选后逐 id 读取规范状态；容量复用相同范围解析，不再扫描其它请求历史。
    # 函数用途: 列出某个会话请求真正派生的子代理编号。
    def subagent_run_ids_for_request(self, request_id: str) -> list[str]:
        return list(dict.fromkeys(str(task.id).strip() for task in SimpleAgent.subagent_runs_for_request(self, request_id)))

    def subagent_runs_for_request(self, request_id: str, *, limit: int | None = None):
        """读取本次请求的规范子树；停止清单作用域下按未结执行责任有界检索，常规调用保留全历史语义。"""
        from .subagents.manager import (
            active_stop_freeze_selection,
            request_scope_runs,
            stop_scope_runs,
        )
        from .subagents.services.persistence.run_index import request_selection

        request_key = str(request_id or "").strip()
        if not request_key:
            return []
        scope_ids, request_key, current_audit_epoch = request_selection(self, request_key)
        freeze_ctx = active_stop_freeze_selection()
        if freeze_ctx is not None:
            source_runs = stop_scope_runs(
                self.subagents,
                scope_ids,
                request_key,
                current_audit_epoch,
                window=freeze_ctx.window,
                limit=limit,
                extra_run_ids=freeze_ctx.extra_run_ids,
                already_counted=freeze_ctx.seen_ids,
                loaded_cache=freeze_ctx.loaded_cache,
                preselected=freeze_ctx.preselected,
                preselected_roots=freeze_ctx.preselected_roots,
                preselected_identity=freeze_ctx.preselected_identity,
            )
        else:
            source_runs = request_scope_runs(
                self.subagents, scope_ids, request_key, current_audit_epoch, limit=limit,
            )
        runs = []
        for task in source_runs:
            task_id = str(getattr(task, "id", "") or "").strip()
            attrs = getattr(task, "attributes", None)
            linked_request = (
                str(attrs.get(CONVERSATION_REQUEST_ID_ATTR) or "").strip()
                if isinstance(attrs, dict)
                else ""
            )
            lineage = {
                task_id,
                str(getattr(task, "root_id", "") or "").strip(),
                str(getattr(task, "parent_id", "") or "").strip(),
                str(attrs.get("conversation_task_id") or "").strip() if isinstance(attrs, dict) else "",
            }
            if (
                task_id
                and (linked_request == request_key or bool(scope_ids.intersection(lineage)))
                and _task_matches_audit_run_epoch(task, current_audit_epoch)
            ):
                runs.append(task)
        if freeze_ctx is not None:
            freeze_ctx.seen_ids.update(str(getattr(task, "id", "") or "").strip() for task in runs if getattr(task, "id", ""))
        return runs

    def scheduler_stop_cleanup(self, run, *, cleanup=None):
        """按 owner 目录和准确取消代次复用停止工位，线程名不暴露 owner 身份。"""
        import hashlib

        from .gateway_parts.stop_convergence import take_scheduler_cleanup

        identity = (str(self.home_paths.owner_home_dir), run['run_id'], run['cancel_requested_at'])
        key = 'scheduler:' + hashlib.sha256(repr(identity).encode()).hexdigest()
        if cleanup is not None:
            from .gateway_parts.control_service import submit_stop_cleanup

            submit_stop_cleanup(key, cleanup, deduplicate=True)
        return take_scheduler_cleanup(key)

    def stop_freeze_selection_scope(
        self,
        *,
        roots: Sequence[str] = (),
        window: tuple[float, float] | None = None,
        extra_run_ids: Iterable[str] = (),
        limit: int | None = None,
        deadline: float | None = None,
    ):
        """在进入停止遍历前对全部目标根做一次批选，彻底消除逐根重扫宿主活跃集。"""
        from .subagents.manager import (
            SubAgentManager,
            creation_run_index,
            stop_freeze_selection_scope,
        )
        from .subagents.services.persistence.run_index import request_selection

        manager = self.subagents
        normalized_roots = sorted({str(root or "").strip() for root in roots if str(root or "").strip()})
        if not isinstance(manager, SubAgentManager) or not normalized_roots:
            return stop_freeze_selection_scope(window=window, extra_run_ids=extra_run_ids)
        selections = {root: request_selection(self, root) for root in normalized_roots}
        identity = manager.persistence._run_index_identity()
        index = creation_run_index(manager, repair_under_creation_guard=False)
        preselected = index.stop_candidate_ids(
            selections,
            window=window,
            limit=limit,
            extra_run_ids=extra_run_ids,
            fail_on_overflow=False,
            deadline=deadline,
        )
        manager.persistence._require_run_index_identity(identity)
        return stop_freeze_selection_scope(
            window=window,
            extra_run_ids=extra_run_ids,
            preselected=preselected,
            preselected_roots=frozenset(selections),
            preselected_identity=identity,
        )

    # LLM: 控制调用方已关闭主链；同一 C 内解析原 request/task 谱系并准备固定子树，返回后不再选择后代。
    #   可重试准入拒绝留作批次的 deferred，由锁外异步清理决定是否重做；created_before 只在重做选择时给出，
    #   之后才创建的 run（例如任务恢复后的新孩子）不会被旧 stop 选中。
    # 函数用途: 为 Gateway 和本地停止交回已关闭权限的固定子代理批次，耗时清理由控制层锁外执行。
    def prepare_request_subagent_stop(
        self, request_id: str, *, reason: str, related_request_ids: tuple[str, ...] = (),
        created_before: float | None = None,
    ):
        from .subagents.authorization_gate import (
            OperationRequest,
            SubagentAuthorityMissing,
            authorize_operation,
        )
        from .subagents.cancellation import (
            CancelSubagentTaskRequest,
            prepare_subagent_stops_for_cleanup,
        )

        with self.subagents.creation_guard():
            identities = tuple(identity for identity in dict.fromkeys((request_id, *related_request_ids)) if identity)
            targets = []
            with nonblocking_sqlite_checkout(), _prepare_stop_selection_scope(self, identities):
                for identity in identities:
                    targets.extend(self.subagent_run_ids_for_request(identity))
            requests = []
            owner_id = str(getattr(self.home_paths, "owner_id", "") or "").strip()
            for run_id in dict.fromkeys(targets):
                target = self.subagents.load(run_id)
                if created_before is not None and max(
                    float(target.created_at or 0.0), float(target.runner_last_attempt_at or 0.0),
                ) > created_before:
                    continue
                authority_absent = False
                try:
                    authorize_operation(self.subagents, OperationRequest(
                        operation="cancel", run_id=run_id, requester_owner=owner_id,
                    ), target=target)
                except SubagentAuthorityMissing as exc:
                    if not owner_id or target.owner != owner_id or target.id != exc.run_id:
                        raise
                    authority_absent = True
                requests.append(CancelSubagentTaskRequest(
                    target, reason, source="conversation_control", authority_absent=authority_absent,
                ))
            return prepare_subagent_stops_for_cleanup(self, requests)


def _prepare_stop_selection_scope(agent: object, identities: tuple[str, ...] = ()):
    """停止交付前按未结执行责任+宿主占槽/中断/活进程/活PTY一次批选候选，避免年积历史和逐根重扫拖慢创建锁。"""
    import sqlite3
    from contextlib import nullcontext

    from .common.subprocess_admission import occupied_runner_attempt_run_ids
    from .concurrency.interrupt import registered_runner_attempt_run_ids
    from .subagents.manager import SubAgentManager
    from .tooling.process_scope import ProcessExecutionScope
    from .tooling.process_session_records import (
        MANAGED_PROCESS_SESSION_SCHEMAS,
        PROCESS_TERMINAL_STATUSES,
    )
    from .tooling.process_session_store import ProcessSessionStore, process_session_store_root
    from .tooling.pty_sessions import pty_session_registry

    manager = getattr(agent, "subagents", None)
    if not isinstance(manager, SubAgentManager) or not identities:
        return nullcontext()
    extra_run_ids: set[str] = set(occupied_runner_attempt_run_ids()) | set(registered_runner_attempt_run_ids())
    runtime_db = getattr(manager, "runtime_db", None)
    open_reader = getattr(runtime_db, "open_subagent_attempt_run_ids", None)
    if callable(open_reader):
        try:
            db_open, _ = open_reader()
        except sqlite3.Error:
            return nullcontext()
        extra_run_ids.update(db_open)
    owner_home_raw = getattr(getattr(agent, "home_paths", None), "owner_home_dir", "")
    if owner_home_raw:
        owner_home = str(Path(str(owner_home_raw)).expanduser().resolve(strict=False))
        store_root = process_session_store_root(owner_home, owner_home)
        if store_root.exists():
            try:
                records, errors = ProcessSessionStore(store_root).list_records(active_only=True)
            except Exception:  # noqa: BLE001 进程表异常时退回完整谱系选择，宁保不漏
                return nullcontext()
            if errors:
                return nullcontext()
            for record in records:
                status = record.get("status") if isinstance(record, dict) else None
                if (
                    not isinstance(record, dict)
                    or record.get("schema") not in MANAGED_PROCESS_SESSION_SCHEMAS
                    or record.get("activation_scope") is not None
                    or not isinstance(status, str)
                    or not status
                    or status in PROCESS_TERMINAL_STATUSES
                ):
                    continue
                raw_scope = record.get("execution_scope")
                if not isinstance(raw_scope, dict):
                    continue
                try:
                    exec_scope = ProcessExecutionScope(**raw_scope)
                except TypeError:
                    continue
                if not isinstance(exec_scope.owner_home, str) or not isinstance(exec_scope.run_id, str):
                    continue
                run_id = exec_scope.run_id.strip()
                if run_id and exec_scope.matches(ProcessExecutionScope(owner_home=owner_home, run_id=run_id)):
                    extra_run_ids.add(run_id)
        with pty_session_registry._lock:
            for launch in pty_session_registry._pending_starts.values():
                if launch.execution_scope.owner_home == owner_home and launch.execution_scope.run_id:
                    extra_run_ids.add(launch.execution_scope.run_id)
            for session in pty_session_registry._sessions.values():
                if session.execution_scope.owner_home == owner_home and session.execution_scope.run_id:
                    extra_run_ids.add(session.execution_scope.run_id)
    scope_factory = getattr(agent, "stop_freeze_selection_scope", None)
    if not callable(scope_factory):
        return nullcontext()
    return scope_factory(roots=identities, window=None, extra_run_ids=extra_run_ids, limit=None)


# LLM: 仅当task_id对应当前活动命名Audit时返回其run_epoch整数，非Audit返回None，链接损坏返回-1。
# 函数用途: 读取活动命名Audit任务当前的执行纪元（run_epoch）。
def _active_audit_run_epoch(agent: object, task_id: str) -> int | None:
    """Return the current epoch only when this id is one active named Audit."""

    store = getattr(agent, "conversation_store", None)
    loader = getattr(getattr(store, 'tasks', None), 'load', None)
    if not callable(loader):
        return None
    try:
        link = loader(task_id)
    except Exception:
        # A lineage read is authorization/state selection.  On corruption do
        # not broaden the query to historical runs.
        return -1
    if link is None:
        return None
    if (
        str(getattr(link, "task_id", "") or "").strip() != task_id
        or str(getattr(link, "work_kind", "") or "").strip().lower() != "audit"
        or str(getattr(link, "status", "") or "").strip().lower() != "active"
    ):
        return None
    try:
        return max(0, int(getattr(link, "run_epoch", 0) or 0))
    except (TypeError, ValueError):
        return -1


# LLM: 校验子代理任务记录上的audit_run_epoch是否与当前活动Audit纪元匹配，防止停止旧纪元或误杀新纪元任务。
# 函数用途: 判断任务记录的Audit纪元是否与预期活动纪元一致。
def _task_matches_audit_run_epoch(task: object, expected: int | None) -> bool:
    if expected is None:
        return True
    if expected < 0:
        return False
    attrs = getattr(task, "attributes", None)
    if not isinstance(attrs, dict):
        return expected == 0
    try:
        observed = max(0, int(attrs.get("audit_run_epoch") or 0))
    except (TypeError, ValueError):
        return False
    return observed == expected


# LLM: 嵌入服务唯一构建入口：记忆语义召回与工具语义检索共用 embedding_model_profile 一个档案引用。
#   档案为空返回 None（只走关键词，不发请求）；档案失效抛 ModelNotConfiguredError，由调用方按结构化 reason
#   降级。只建客户端，不发网络请求。改这里要同步 test_embedding_service 与 test_embedding_model_profile。
# 函数用途: 从真实Agent委托唯一显式嵌入工厂，保原档案读取与客户端构造调用点。
def _embedding_client(agent: object):
    from .retrieval.embedding_factory import embedding_client_for_resources
    from .settings.embedding_profile import embedding_model_config

    return embedding_client_for_resources(getattr(agent, "config", None), getattr(agent, "home_paths", None),
        profile_resolver=lambda profile_id: embedding_model_config(agent, profile_id))


# LLM: 只管日志去重：结构化诊断 status 每次照写，不受影响。owner 取 agent.home_paths.owner_id（没有就是空串）。线程安全。
# 函数用途: 委托唯一owner/reason日志去重集合，不在core保第二缓存。
def _first_profile_warning(agent: object, reason: str) -> bool:
    from .retrieval.embedding_factory import first_profile_warning_for_owner

    return first_profile_warning_for_owner(
        str(getattr(getattr(agent, "home_paths", None), "owner_id", "") or ""), reason)


# LLM: 构建失败仅影响派生向量检索；诊断必须区分未开启、未配置、档案失效和初始化失败，不记录密钥或异常正文。
#   “档案不可用”的警告同一进程里同一 (owner, 原因) 只打一次（_first_profile_warning），诊断照旧每次写。
# 函数用途: 委托显式嵌入工厂填写原诊断，并保原_embedding_client调用点。
def _build_memory_embedder(agent: object, *, diagnostics: dict[str, str] | None = None):
    from .retrieval.embedding_factory import build_memory_embedder_for_resources

    return build_memory_embedder_for_resources(getattr(agent, "config", None), getattr(agent, "home_paths", None),
        diagnostics=diagnostics, client_factory=lambda: _embedding_client(agent),
        warning_once=lambda reason: _first_profile_warning(agent, reason), logger=logging.getLogger(__name__))


# LLM: 生产语义通道 = 客户端 + 由同一客户端算出的空间身份，二者同生同灭（P14 第 2 条）：身份建不起来就关掉通道、
#   诊断记 MEMORY_EMBEDDING_IDENTITY_UNAVAILABLE，绝不把"有客户端、身份为 None"交给 JsonlMemory（None 是给测试和
#   通用组件的不管理模式）。只建对象、不发网络请求。改这里要同步 test_vector_identity 的接线用例。
# 函数用途: 委托同客户端identity工厂，并保原_build_memory_embedder调用点与降级。
def _memory_semantic_channel(agent: object, status: dict[str, str]) -> tuple[object | None, dict[str, str] | None]:
    from .retrieval.embedding_factory import memory_semantic_channel_for_resources

    return memory_semantic_channel_for_resources(getattr(agent, "config", None), getattr(agent, "home_paths", None), status,
        embedder_factory=lambda: _build_memory_embedder(agent, diagnostics=status), logger=logging.getLogger(__name__))


# LLM: 工具语义检索只守自己的开关 tool_vector_search_enabled，模型与凭据来自 embedding_model_profile 档案（与记忆共用）；
#   档案失效也降级 None（只走关键词），不能让语义工具检索把 Gateway 组合拉崩。只建客户端，不发网络请求。
# 函数用途: 按共享嵌入档案创建工具语义检索用的嵌入客户端。
def _build_tool_embedder(agent: object):
    """Build the real semantic provider for tool retrieval when explicitly configured."""

    config = getattr(agent, "config", None)
    if not getattr(config, "tool_vector_search_enabled", False):
        return None
    from .backends.errors import ModelNotConfiguredError

    try:
        return _embedding_client(agent)
    except ModelNotConfiguredError as exc:
        logging.getLogger(__name__).warning("工具语义检索档案不可用（%s）；只走关键词", exc.profile_reason)
        return None


# LLM: 最早身份与工作区门先于副作用；按可信启动配置冻结宿主根并显式加载守卫，重建时仍沿该根重新加载，不读另一环境根。
# 函数用途: 准备Agent构造期配置与宿主运行基础并设置原模型环境；只保存请求root，避免在规范Home/owner私有初始化前创建其父链。
def _initialize_agent_construction(agent, config: AgentConfig, root):
    from .settings.secret_ref import freeze_managed_secret_environment

    config = freeze_managed_secret_environment(config)
    host = home_paths(configured_home_root(config))
    frozen_guard = runtime_guard_policy(home_root=host.root)
    config = replace(config, my_agent_home=str(host.root),
                     host_home_snapshot=ConfiguredHomeSnapshot(host.root, str(host.root)),
                     runtime_guard_policy=frozen_guard)
    agent.config = config
    _export_model_endpoint_env(config)
    agent.runtime_guard_policy = frozen_guard
    from .agent_core.model.llm_metrics import make_record_sink
    from .contracts.model_call_ledger import ModelCallLedgerOptions

    # 共用一份线程安全账本和零 I/O sink；终态写入时读取实时开关，构造期关闭也能热开启。
    agent._model_call_ledger = ModelCallLedger(ModelCallLedgerOptions(record_sink=make_record_sink(agent)))
    agent.root = Path(root)
    return config


# 本进程已经准备好的全局家目录：根目录的路径 → 准备完那一刻它的身份和修改时间。
_PREPARED_HOMES: dict[Path, tuple[int, int, int]] = {}


# LLM: 全局目录（共享模板、内置技能镜像和索引、各级文件夹）对所有人是同一份，进程第一次用到时准备好就够了，不必每换一个用户再核一遍。
#   根目录里少了、多了或换了东西，它的修改时间就变，下一个用户上来时照旧重新准备一遍。
# 函数用途: 返回全局路径；这个进程还没准备过、或根目录有变化时，先把全局目录准备好。
def _prepared_global_home(root) -> MyAgentHomePaths:
    paths = home_paths(root)
    if _PREPARED_HOMES.get(paths.root) != _folder_stamp(paths.root):
        paths = ensure_my_agent_home(root)
        _PREPARED_HOMES[paths.root] = _folder_stamp(paths.root)
    return paths


# 函数用途: 文件夹的身份和修改时间；还没有这个文件夹时是全零，不会等于任何准备好的家目录。
def _folder_stamp(folder: Path) -> tuple[int, int, int]:
    try:
        info = os.stat(folder)
    # absent: 第一次启动，家目录还没建
    except FileNotFoundError:
        return (0, 0, 0)
    return (info.st_dev, info.st_ino, info.st_mtime_ns)


def _resolve_home_paths(config: AgentConfig):
    root = configured_home_root(config)
    paths = _prepared_global_home(root)
    owner = ensure_owner_home(paths.root, owner_identity_from_config(config))
    _register_owner_ref_if_possible(paths, owner)
    return home_paths_with_owner(paths, owner)


# LLM: 尽力向全局owner索引登记当前owner引用，磁盘只读或OSError时静默忽略而不阻断Agent初始化。
# 函数用途: 在可写环境下注册owner索引记录。
def _register_owner_ref_if_possible(paths, owner) -> None:
    try:
        register_owner_ref(paths, owner)
    except OSError:
        return


# LLM: 宽限期只从现有配置 orphan_supervision_interval_seconds 推出（waiting_grace_seconds），同一个值既是存量 waiting 的
#   宽限期，也是“子代理刚终态、完成唤醒还在发布途中”的窗口；查询绑定 agent，调用时才读会话存储与子代理。
# 函数用途: 组装定时执行收口用的后续工作判定策略，注入 SchedulerService。
def _scheduler_follow_up_policy(agent: SimpleAgent) -> SchedulerFollowUpPolicy:
    grace = waiting_grace_seconds(getattr(agent.config, "orphan_supervision_interval_seconds", 0))
    return SchedulerFollowUpPolicy(partial(task_follow_up_facts, agent, recent_seconds=grace), grace)


# LLM: 挂接的目录准备回调只在真实OPEN路由前执行，不在manager构造期连接MCP；子权限边界保持。
#   子代理继承父级的有效项目根目录，但绝不从管理员Full Access会话继承缺失的owner边界墙；
#   子代理权限独立封顶于WorkspaceWrite并留在结构化owner/task范围内。
# 函数用途: 创建子代理管理器并绑定原能力配置读口；共享工作区但不递归传递管理员全盘权限；
def _build_subagent_manager(agent: SimpleAgent, paths: dict) -> SubAgentManager:
    from .capability.runtime_config_reload import capability_config_for_paths

    workspace_root = agent.effective_workspace_root
    workspace_roots = agent.effective_workspace_roots
    child_owner_scope_root = str(getattr(agent.home_paths, "owner_home_dir", "") or "")
    manager = SubAgentManager(
        paths["subagent_workspace"],
        local_store=agent.local_store,
        collaboration_store=agent.collaboration_store,
        conversation_store=agent.conversation_store,
        workspace_root=workspace_root,
        workspace_roots=workspace_roots,
        role_template_dirs=agent.config.subagent_role_template_dirs,
        debug_trace_level=agent.config.subagent_debug_trace_level,
        takeover_chain_max_depth=agent.config.subagent_takeover_chain_max_depth,
        owner_id=str(getattr(agent.home_paths, "owner_id", "") or ""),
        owner_home_dir=str(getattr(agent.home_paths, "owner_home_dir", "") or ""),
        # B 切片：配置显式执行模式透传（空 = 挂载逻辑按 home 推断，兼容存量）。
        execution_mode=str(getattr(agent.config, "execution_mode", "") or ""),
        owner_scope_root=child_owner_scope_root,
        owner_policy_snapshot=lambda: owner_policy_for_new_work(agent).to_dict(),
    )
    from .scheduler.effect_scope import scheduled_child_deadline

    manager.home_paths = agent.home_paths
    manager.scheduled_child_deadline = partial(scheduled_child_deadline, agent.scheduler_repository)
    # 保留原构造root及准确覆盖路径，每次恢复读取同一配置权威，不从owner或任务目录猜位置。
    manager.recovery_capability_config = partial(
        capability_config_for_paths, root=agent.root, user_path=agent.capability_config_path,
    )
    agent.capability_router._ensure_mcp_catalog = partial(agent.ensure_mcp_catalog_ready, agent.capability_router)
    return manager


# F11④ 多用户隔离 / admin 降权：任何 owner 默认只看/写自己的 owner home 与 shared。
# 本地 local/main 是结构化管理员身份，但只有显式 full-access 配置才解除 owner 墙；
# 普通 owner 即使私自把配置写成 full-access 也会降回 workspace-write。旧的临时 grant
# 在长驻 Gateway 中会在构造时冻结、到期后仍保留权限，因此不再作为 Full Access 来源。


# LLM: 进程cwd绝不授予工作区权限；只要owner隔离围栏生效即收回owner home，仅local/main显式Full Access保留外部根。
# 函数用途: 为 WorkspaceOnly 身份把默认工作区收回 owner home，避免从 /root 启动就污染系统目录。
def _owner_scoped_workspace_override(
    agent: SimpleAgent, config: AgentConfig
) -> tuple[Path, list[Path]] | None:
    """owner 墙有效时返回 (owner_home, [owner_home])；Full Access 时返回 None。"""
    owner_scope_root, _access_mode = resolve_owner_scope_and_access(agent.home_paths, config, agent.owner_policy)
    if not owner_scope_root:
        return None
    owner_home = step_real_path(Path(owner_scope_root).expanduser())
    return owner_home, [owner_home]


# LLM: 提示词、文件系统工具与进程工具共用此规范化工作区视图，兼容源码与无源码字节码发行入口。
# 函数用途: 返回当前代理唯一有效的主工作区和根列表。
def _effective_workspace_scope(agent: SimpleAgent, config: AgentConfig) -> tuple[Path, list[Path]]:
    """返回 prompt、文件工具和 shell 共用的唯一有效工作区。"""
    package_entry = any((agent.root / name).is_file() for name in ("__main__.py", "__main__.pyc"))
    workspace_root = agent.root.parent if package_entry else agent.root
    workspace_roots = [
        workspace_root,
        *[root for root in agent.workspace_roots if root != agent.root],
    ]
    if scoped_workspace := _owner_scoped_workspace_override(agent, config):
        return scoped_workspace
    return workspace_root, workspace_roots


# 工具目录每页最多展示多少条：分页起点与单条截断沿用 ToolRegistryParams 默认值（2026-09-28 参数减量降为常量）。
TOOL_CATALOG_LIMIT_COUNT = 80
# 单个工具详情在提示词里的截断字数：超长详情只留前 4000 字，防止目录膨胀。
TOOL_DETAIL_MAX_CHARS = 4000
# 每次注入 prompt 的“工具详细说明”条数上限：调大只多花 token、调小会漏工具；
# 2026-09-28 参数减量从配置降为常量（值不变）。
TOOL_RETRIEVAL_LIMIT_COUNT = 12


def _tool_registry_host_exclusive_kwargs(home_paths: object, config: AgentConfig) -> dict[str, object]:
    """公共合同先行时保持旧注册器构造；新注册字段已落地时转运唯一来源投影。"""
    if 'host_exclusive_paths' not in ToolRegistryParams.__dataclass_fields__:
        return {}
    return {'host_exclusive_paths': host_exclusive_paths(home_paths, config)}


def _owner_tool_binder(agent: SimpleAgent, operation_store):
    """原表和权限视图共用宿主检查，不从本轮路径权限、MCP 目录或调用参数推断身份。"""
    from .user_space.task_credential_http import credential_authenticated_request
    from .user_space.task_credentials import credential_headers

    home = agent.home_paths
    owner_id = str(getattr(home, "owner_id", "") or "local/main")
    owner_root = runtime_owner_root(agent)

    def resolve(ref, url):
        return credential_headers(agent, ref, url)

    def authenticate(ref, request, send):
        return credential_authenticated_request(agent, ref, request, send=send)

    def bind(registry, source_tools):
        if (agent.home_paths is not home or registry.operation_owner_id != owner_id
                or registry.operation_store is not operation_store
                or registry._construction_params.artifact_root != owner_root):
            raise PermissionError("工具表与原属主或操作账本不一致，无法绑定。请重新构造属主工具表。")
        if source_tools is not None:
            # 不从别的门面借用绑定，也不把源表已撤下的绑定重新授予视图。
            source = source_tools.get("web_fetch")
            if (getattr(source, "network_agent", None) is not agent
                    or getattr(source, "credential_resolver", None) is not resolve
                    or getattr(source, "credential_authenticator", None) is not authenticate):
                raise PermissionError("来源工具的属主绑定已变化，无法构造权限视图。请重新加载属主工具表。")
        web = registry.tools["web_fetch"]
        web.network_agent = agent
        web.credential_resolver = resolve
        web.credential_authenticator = authenticate

    return bind


# LLM: ToolRegistry唯一装配入口；原defer/owner/凭据/审批不变，动态内网名单缺agent.config时按空集关闭而非异常。
# 函数用途: 按身份和工作区装配工具及动态内网配置，完整agent与显式配置装配宿主共用原接线。
# LLM: 只给当前owner工具表注入真实Agent供节点库/源会话读取；推送仍走原Registry审批和出站单向网络门，构造不外发。
# 函数用途: 构造当前用户工具表并绑定原宿主依赖，不复用另一owner的推送上下文。
def _build_tool_registry(agent: SimpleAgent, config: AgentConfig, *, defer_mcp_connect: bool = True) -> ToolRegistry:
    from functools import partial

    from .settings.secret_ref import managed_secret_environment_names
    from .tooling.self_context import tool_self_context
    from .user_space.approval_mode import read_approval_mode, read_permission_state

    workspace_root = agent.effective_workspace_root
    workspace_roots = agent.effective_workspace_roots
    owner_scope_root, access_mode = resolve_owner_scope_and_access(agent.home_paths, config, agent.owner_policy)
    effective_path_access_mode = (
        "full" if access_mode == "full-access" and not owner_scope_root else config.path_access_mode
    )
    from .capability.package_resources import (
        package_resource_reference_schema,
        resolve_package_resource,
    )

    # 这里只绑定解析入口；使用时仍由原能力授权核验，构造不启动插件。
    source_resolver = partial(resolve_package_resource, agent)
    source_ref_schema = package_resource_reference_schema()
    operation_store = select_operation_store(agent)
    return ToolRegistry(
        ToolRegistryParams(
            live_config=config,
            capability_provider=lambda: capability_config_for_agent(agent),
            workspace_root=workspace_root,
            workspace_roots=workspace_roots,
            owner_scope_root=owner_scope_root,
            owner_type=_tool_registry_owner_type(agent),
            protected_persona_root=_protected_persona_root(agent),
            remote_push_agent=agent,
            bind_owner_tools=_owner_tool_binder(agent, operation_store),
            # 沙箱只在 owner 隔离时用它拒绝读取其它 owner 与配置（开关打开时对非本机管理员还有用户家目录）；
            # full access 视图不生效，所以这里无条件给出。
            host_private_roots=owner_hidden_host_roots(
                agent.home_paths, config, platform_hides_host_paths=sandbox_hides_host_paths()),
            full_access_other_owner_homes=config.sandbox_full_access_other_owner_homes,
            host_credential_env_names=managed_secret_environment_names(config),
            owner_quota_max_bytes=(
                max(0, int(getattr(agent.owner_policy, "max_disk_mb", 0))) * 1024 * 1024
                if owner_scope_root
                else 0
            ),
            owner_quota_policy_available=not any(
                str(error.get("context") or "") == "owner_policy.quota"
                for error in getattr(agent.owner_policy, "load_errors", ())
                if isinstance(error, dict)
            ),
            max_chars=config.tool_read_max_chars,
            max_entries=config.tool_list_max_entries,
            max_matches=config.tool_search_max_matches,
            web_max_chars=config.tool_web_max_chars,
            http_timeout=config.tool_http_timeout,
            gateway_port=config.gateway_port,
            allowed_private_hosts=tuple(config_value_or_default(config, "allowed_private_hosts") or ()),
            allowed_private_hosts_provider=lambda: tuple(config_value_or_default(getattr(agent, "config", None), "allowed_private_hosts") or ()),
            catalog_limit=TOOL_CATALOG_LIMIT_COUNT,
            catalog_mode=config.tool_catalog_mode,
            catalog_categories=config.tool_catalog_categories,
            catalog_deferred_categories=config.tool_catalog_deferred_categories,
            tool_detail_max_chars=TOOL_DETAIL_MAX_CHARS,
            retrieval_limit=TOOL_RETRIEVAL_LIMIT_COUNT,
            vector_search_enabled=True,
            shell_tool_timeout=config.tool_shell_timeout,
            process_session_wait_slice_seconds=(capability_config_for_agent(agent) or CapabilityConfig()).process_session_wait_slice_seconds,
            shell_tool_output_max_chars=config.tool_shell_output_max_chars,
            tool_shell_demote_after_seconds=config.tool_shell_demote_after_seconds,
            tool_shell_demoted_nice=config.tool_shell_demoted_nice,
            pty_session_idle_timeout_minutes=config.pty_session_idle_timeout_minutes,
            pty_max_sessions=config.pty_max_sessions,
            pty_max_sessions_per_owner=config.pty_max_sessions_per_owner,
            path_access_mode=effective_path_access_mode,
            path_dangerous_roots=config.path_dangerous_roots,
            access_mode=access_mode,
            file_source_resolver=source_resolver,
            file_source_ref_schema=source_ref_schema,
            artifact_read_budget_max_chars=config.tool_artifact_read_budget_max_chars,
            artifact_default_read_chars=ARTIFACT_DEFAULT_READ_CHARS,
            disabled_tools=sorted(fixed_owner_disabled_tools(agent)),
            owner_policy_reader=partial(owner_policy_for_new_work, agent),
            network_boundary_check=partial(_attach_owner_network_scope, agent=agent, cap_existing=True),
            artifact_root=runtime_owner_root(agent),
            artifact_backup_root=agent.home_paths.owner_artifact_backups_dir,
            runtime_guard_policy=getattr(agent, "runtime_guard_policy", None),
            mcp_servers=getattr(config, "mcp_servers", {}),
            mcp_servers_provider=partial(_tool_registry_mcp_servers, agent, config, access_mode),
            defer_mcp_connect=defer_mcp_connect,
            plugin_owner=resolve_owner_home(agent.home_paths.root, owner_identity_from_config(config)),
            runtime_repo=getattr(getattr(agent, "subagents", None), "runtime_db", None),
            capability_pack_mcp_idle_stop_seconds=int(getattr(config, "capability_pack_mcp_idle_stop_seconds", 600)),
            tool_embedder=_build_tool_embedder(agent),
            operation_store=operation_store,
            operation_store_required=True,
            operation_owner_id=str(
                getattr(agent.home_paths, "owner_id", "") or "local/main"
            ),
            approval_mode_reader=partial(read_approval_mode, agent.home_paths),
            permission_state_reader=partial(read_permission_state, agent.home_paths),
            self_context_provider=partial(tool_self_context, agent),
            plugin_gate_reviewer=_build_plugin_gate_reviewer(agent, config),
            **_tool_registry_host_exclusive_kwargs(agent.home_paths, config),
        )
    )


# LLM: 计算机使用 MCP 装配（含只看档收窄）单独成函数，保持 _build_tool_registry 在函数硬阈值内；
#   总开关关、只开观察时仍装配同一个服务，但只交出 observe_window，不 import 上游执行器。
#   /permissions 只改owner策略文件，同一owner agent不重建；构造时冻结的 access_mode 会让降级后的 computer_use 一直挂着
#   （2026-11-17 W3 live：Full Access 切到默认确认后 move_mouse 仍不经确认又执行两次）。所以每个运行边界经同一个
#   permission_config 映射重求访问模式；策略读不出时按非 full-access（不挂载）。没有owner策略文件的调用方照旧用传入值。
# 函数用途: 按配置、owner 身份和本轮权限模式组装计算机使用 MCP 服务表，交给工具注册参数。
def _tool_registry_mcp_servers(agent: SimpleAgent, config: AgentConfig, access_mode: str):
    home = getattr(agent, "home_paths", None)
    if hasattr(home, "owner_tool_policy_json"):
        try:
            live = permission_config(config, home)
        except ValueError:
            access_mode = "workspace-write"
        else:
            if live is not config:
                access_mode = resolve_owner_scope_and_access(home, live, getattr(agent, "owner_policy", None))[1]
    return _live_tool_registry_mcp_servers(agent, config, access_mode)


# LLM: 仅在运行边界调用，保持原管理员和权限限制；只返回配置，不启动进程。
# 函数用途: 用当前配置生成计算机使用服务的档位。
def _live_tool_registry_mcp_servers(agent: SimpleAgent, config: AgentConfig, access_mode: str):
    computer_use_enabled = bool(getattr(config, "computer_use_enabled", False))
    observation_enabled = bool(getattr(config, "computer_use_observation_enabled", False))
    return with_computer_use_observation(
        computer_use_mcp_servers(
            getattr(config, "mcp_servers", {}),
            ComputerUseTier(
                enabled=computer_use_enabled,
                is_local_admin=is_local_admin_owner(agent.home_paths),
                access_mode=access_mode,
                observe_only=not computer_use_enabled and observation_enabled,
            ),
        ),
        enabled=observation_enabled,
    )


# LLM: 组合根注入规范 owner 与 config，池提供方只取 Gateway 已有池；构造不读安装表、不起进程或监听器。
#   B5×B7 接线：M 线总开关（plugin_events_enabled）关着时 v8 插件"收紧不问"（设计稿 267/337 行裁定），
#   这里返回 None 就等于"没有门"——执行器照宿主原裁决走，收紧不会因此变松（关掉开关只会少一层收紧，
#   绝不会把 ask/deny 变成 allow）。选装配点而不是征询点的理由：这是唯一拿得到宿主 config 的权威位置，
#   且与 B7 的启用闸同一时机，开关语义与 yaml"修改后重启 Gateway 生效"完全一致。
# 函数用途: 给主代理和同进程子代理的工具表接入 B5 共用池征询；总开关关着时不接。
def _build_plugin_gate_reviewer(agent: SimpleAgent, config: AgentConfig):
    from .gateway_parts.plugin_panels_http import current_plugin_channel_pool
    from .plugin_events.tool_gate_review import (
        GateWiring,
        PluginGateReviewer,
        enabled_gate_installations,
    )

    if not config.enable_plugins or not config.enable_tools:
        return None
    if getattr(config, "plugin_events_enabled", False) is not True:
        return None
    owner = resolve_owner_home(agent.home_paths.root, owner_identity_from_config(config))
    return PluginGateReviewer(GateWiring(owner, config, current_plugin_channel_pool, enabled_gate_installations)).review


# LLM: manifest 的 owner 类型来自已解析 home identity，不从消息、prompt 或路径字符串猜测。
# 函数用途: 区分本地主代理与远程 user/group owner 的工具权限展示语义。
def _tool_registry_owner_type(agent: SimpleAgent) -> str:
    home_paths = getattr(agent, "home_paths", None)
    provider = str(getattr(home_paths, "owner_provider", "") or "").strip().lower()
    owner_kind = str(getattr(home_paths, "owner_kind", "") or "").strip().lower()
    if provider in {"", "local"} and owner_kind in {"", "main"}:
        return "main_agent"
    return owner_kind or "owner"


# LLM: 只把真实home/policy传给唯一quota公式；不扫描、不写文件，联验原core及资源工厂。
# 函数用途: 在原Agent初始化时构造同owner空间准入器，默认公式与坏账处理不变。
def _build_owner_quota_enforcer(
    agent: SimpleAgent,
) -> OwnerQuotaEnforcer | None:
    from .memory_store.owner_resources import build_owner_memory_quota

    return build_owner_memory_quota(agent.home_paths, agent.owner_policy)


# LLM: 始终返回当前owner的home目录作为受保护人格根，不随临时admin文件访问豁免而解除SOUL/AGENTS写保护。
# 函数用途: 返回受宿主确认门保护的当前owner人格根目录路径字符串。
def _protected_persona_root(agent: SimpleAgent) -> str:
    """人格确认根不随临时 admin 文件访问豁免消失。"""
    return str(getattr(getattr(agent, "home_paths", None), "owner_home_dir", "") or "")


# LLM: 哈希投影只来自持久引用行；包的 activation 验证另由 restricted(expected_refs) 执行，不能只比较该字典。
# 函数用途: 从任务原引用收集公开正文或整包摘要，供同一快照裁剪检查。
def _add_skill_snapshot_hashes(target: dict[str, str], value: object) -> None:
    if not isinstance(value, list):
        return
    for item in value:
        if not isinstance(item, dict):
            continue
        stable_id = str(item.get("stable_id") or "").strip()
        content_sha256 = str(item.get("content_sha256") or "").strip()
        if stable_id and content_sha256:
            target[stable_id] = content_sha256


# LLM: Gateway 状态与安全重启仍限本机管理员；user_config 按可信 owner 身份自行缩窄模型 schema 与执行动作，不能把 legacy 配置能力给普通用户。
#   audit_records 与 user_config 同范围注册（执行时再按 owner 控制与管理员许可裁决）；admin_controls 只按 is_permission_admin 注册。
#   record_lesson只按原子代理开关隐藏；普通/群手动总结只产本owner候选，迁移工具只prepare/status，正式确认仍走原人类控制。
#   self_map只登记原公开读口，不受子代理开关影响；具体可见性仍由本轮快照与父授权交集控制。
#   当前群只读历史默认不注册；显式开启时才加载工具，每次执行仍检查部署开关和实时群边界。
# 函数用途: 把配置、审计、编排、检索、记忆、消息和只读自我目录装入当前 owner 的 registry。
def _register_orchestration_tools(agent: SimpleAgent) -> None:
    # Gateway 状态包含宿主 PID、配置和日志路径，只向本机管理员主代理提供；普通 owner
    # 不注册这项能力，从工具快照源头避免跨用户泄露。
    if str(getattr(agent.tools, "owner_type", "") or "") == "main_agent":
        agent.tools.register(GatewayStatusTool(agent))
        # 结构身份不变，策略开关在每轮可用性快照中读取。
        agent.tools.register(RestartGatewayTool(agent), live_gate="enable_gateway_restart_tool")
        # learnpack：把整理好的目录打成能力包/插件包（只打包不安装，默认收起），第一期只给本机管理员。
        agent.tools.register(PackageBuildTool(agent))
        # learnpack：按"自动装"开关安装她打的包，开关关着只开待确认安装单（默认收起），同样只给本机管理员。
        agent.tools.register(PackageInstallTool(agent))
    # 所有owner只总结自己的当前执行；工具核验原scope，正式发布仍由人类确认。
    agent.tools.register(SkillSummarizeTool(agent))
    from .tooling.compact_policy_tool import CompactPolicyTool

    agent.tools.register(CompactPolicyTool(agent))
    # 普通 user 也能经原 owner/thread 设置服务操作自己的决策覆盖；group/未知 owner 不扩权。
    # 统一审计工具同一范围注册：只读本人结构化记录，跨用户审计另需管理员明确许可（工具内复核）。
    if str(getattr(agent.tools, "owner_type", "") or "") in {"main_agent", "user"}:
        agent.tools.register(UserConfigTool(agent))
        agent.tools.register(AuditRecordsTool(agent))
    # 管理员专用管控（各用户 Jev/审计开关、跨用户审计许可）只按唯一管理员判断 is_permission_admin 注册。
    if is_permission_admin(agent.home_paths):
        agent.tools.register(AdminControlsTool(agent))
    agent.tools.register(CapabilityRequestTool(agent))
    agent.tools.register(TaskProgressTool(agent))
    agent.tools.register(GetGoalTool(agent))
    agent.tools.register(CreateGoalTool(agent))
    agent.tools.register(UpdateGoalTool(agent))
    agent.tools.register(StopNamedWorkTool(agent))
    # skill 树第一期:skill_search 检索台(千级冷路,prompt 零索引成本)。
    agent.tools.register(SkillSearchTool(agent))
    from .capability.skill_feedback_tool import SkillFeedbackTool
    from .tooling.skill_transfer_tool import SkillTransferTool

    agent.tools.register(SkillTransferTool(agent))
    agent.tools.register(SkillFeedbackTool(agent))
    # 历史检索台(对标 长期助手 session_search 三模式):封装 LocalStore 的 FTS5/最近列表/
    # 时间窗,让模型能查/翻本地历史记录(记忆、产物、归档),零 LLM 成本纯读。
    agent.tools.register(SessionSearchTool(agent))
    # 已连接消息通道的原生外发能力:目标固定为当前 owner,附件只接受 owner registry 已登记文件。
    # 对标 长期助手 send_message 与 通道运行时 ReplyPayload(mediaUrls),不再让模型误以为“只能写文件不能发”。
    agent.tools.register(SendMessageTool(agent))
    # 通知机器人：给当前用户以外的人发通知；没配置或当前用户不能用时，每轮快照不给模型看。
    agent.tools.register(NotifyPeopleTool(agent))
    # 长期记忆写入:记"需要时才想起"的具体事实/事件到 owner memory(对标 长期助手 memory_tool)。
    agent.tools.register(RememberTool(agent))
    # 长期记忆只读检索:自动召回漏掉时主模型自己按当前 owner 与范围查一次(P5-A 缺口 2);
    # 每轮快照读取可用性开关，关闭时保留实现登记并标为不可用。
    agent.tools.register(MemorySearchTool(agent), live_gate="enable_memory_search_tool")
    # 人格文件写入:用户表达长期人设/画像/称呼/工作约定时,直接落 SOUL/USER/AGENTS.md(每轮注入,
    # 真正塑造每次交互)。区别于 remember——人设走这个,不进 memory(否则模型惯性把称呼/偏好塞进记忆)。
    agent.tools.register(UpdatePersonaTool(agent))
    # 模型目录自助管理:用户口头要求加/换/改/删模型时,主会话代理直接走唯一配置服务,不必自己进 /model 填表;
    # 开关在主配置 enable_model_profile_tool,密钥只经工具参数传一次且回执不回显。
    agent.tools.register(ManageModelsTool(agent), live_gate="enable_model_profile_tool")
    # owner 持久计划使用会话唤醒链；它不是子代理轮询或推进工具。
    agent.tools.register(ScheduleTool(agent))
    from .tooling.task_credential_tool import RequestCredentialsTool
    agent.tools.register(RequestCredentialsTool(agent))
    from .tooling.tool_program import ToolProgramTool

    # 原快照和每次执行都核查开关；程序不能借包装器发现/执行未授权工具。
    agent.tools.register(ToolProgramTool(lambda: _live_tool_program_enabled(agent)), live_gate="tool_program_enabled")
    from .tooling.feishu_cloud_tool import FeishuCloudTool

    agent.tools.register(FeishuCloudTool(agent))
    from .tooling.feishu_auth_tool import FeishuAuthTool

    agent.tools.register(FeishuAuthTool(agent))
    # 内网主机出站授权:用户点名的内网监控目标(跨机数据源)经属主确认后进白名单,解除
    # NETWORK_PRIVATE_HOST_BLOCKED;不放松出站闸本身,只接通闸已内置的 allowed_private_hosts。
    # 高吞吐数据流盯守摄取层:代码层结构化预聚合/初筛/背压把 100+/s 压成候选批,主代理与
    # 所有 Agent 共用；游标和统计跨轮、跨重启持久，业务定性始终留给模型。
    # 会话间消息:同一 owner 内的会话可以互发消息(第一期只开给管理员,判定在 conversation.session_messaging)。
    # 关闭时按结构化可用性判定直接不注册,模型工具列表里根本不出现它(不是"调用时才拒绝");
    # 注册在 enable_subagents 门控之前,不因子代理总开关关闭而消失。
    # 配置读不了(无读权限、路径是目录)或有非法值(校验抛 ValueError)时 capability_config_for_agent 返回 None,这里算一次兜到默认实例,
    # 三处共用:否则主代理构造会直接崩在属性读取上。
    session_capability_config = capability_config_for_agent(agent) or CapabilityConfig()
    from .tooling.channel_messages_tool import ChannelMessagesTool

    agent.tools.register(ChannelMessagesTool(agent), live_gate="feishu_chat_history_enabled")
    if session_messaging_tool_visible(agent.home_paths, session_capability_config):
        agent.tools.register(SendSessionMessageTool(agent))
    # 会话间派活:第一期只开给管理员,并单独看派活开关;条件不满足时工具不进 registry。
    if session_task_tool_visible(agent.home_paths, session_capability_config):
        agent.tools.register(CreateSessionTaskTool(agent))
        agent.tools.register(GetSessionTaskTool(agent))
        agent.tools.register(CancelSessionTaskTool(agent))
    # 列本 owner 会话:只读清单(无正文),给上面两类发送工具选目标;可见性与它们同源,任一管理员开关开着才注册。
    if list_owner_sessions_tool_visible(agent.home_paths, session_capability_config):
        agent.tools.register(ListOwnerSessionsTool(agent))
    # 增量结论账(收尾一公里):确认一条结论就持久化一条到 findings.jsonl,收尾崩/重派/
    # 被取消都不丢;整合/收口层从账合并,最终报告只是汇总视图。子代理与主代理长任务共用。
    from .agent_core.self_map_bootstrap import register_self_map

    register_self_map(agent)
    agent.tools.register(CreateSubagentsTool(agent), live_gate="enable_subagents")
    agent.tools.register(ListAgentsTool(agent), live_gate="enable_subagents")
    agent.tools.register(CancelSubagentsTool(agent), live_gate="enable_subagents")
    agent.tools.register(SendGuidanceTool(agent), live_gate="enable_subagents")
    agent.tools.register(ResolveCapabilityRequestsTool(agent), live_gate="enable_subagents")
    # 未决申请收件箱:只读;工具的可用性每次快照现读能力开关 orchestration_pending_inbox_enabled,关着时模型看不到也调不了。
    agent.tools.register(ListPendingRequestsTool(agent), live_gate="enable_subagents")
    # 子代理可复用经验账(record_lesson):只写当前 child run 的 lessons.jsonl,收尾时随结果交回父级;
    # 注册表默认隐藏,只随子代理 allowed_tools 显式下发,主线程没有 child run 不提供。
    agent.tools.register(RecordLessonTool(agent), live_gate="enable_subagents")
    # 原生交接板(manage_handoff_board)与需求溯源(manage_requirement_provenance):默认延迟收起(default_deferred=True);
    # 首轮工具面保持原 29 项,需按需通过 tool_search 发现或由具备直属下级管理权限的协调代理加载使用。
    agent.tools.register(ManageHandoffBoardTool(agent), live_gate="enable_subagents")
    agent.tools.register(RequirementProvenanceTool(agent), live_gate="enable_subagents")


# LLM: 工具执行复用能力读口，读取失败时关闭；注册时只绑定回调，不冻结策略。
# 函数用途: 在 tool_program 真正使用时复核当前能力开关。
def _live_tool_program_enabled(agent: SimpleAgent) -> bool:
    capability = capability_config_for_agent(agent)
    return bool(capability and capability.tool_program_enabled)


__all__ = [
    "AgentRunResult",
    "CapabilityRequestTool",
    "CancelSubagentsTool",
    "ResolveCapabilityRequestsTool",
    "CODING_SUBAGENT_TOOLS",
    "CreateSubagentsTool",
    "ListAgentsTool",
    "ManageHandoffBoardTool",
    "ONE_SHOT_TOOL_NAMES",
    "PARENT_PLANNER_READ_TOOLS",
    "READ_ONLY_SUBAGENT_TOOLS",
    "RequirementProvenanceTool",
    "SendGuidanceTool",
    "SimpleAgent",
    "TaskProgressTool",
]
