"""按文件代次刷新已注册配置的热更新开关与自学习策略字段；不写配置、不授予写权限。"""
from __future__ import annotations

import threading
import time
import weakref
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from types import MappingProxyType

from ..common.cache_freshness import cache_entry_trustworthy, cache_stat_signature
from .config import AgentConfig, load_config, normalize_agent_memory_config
from .memory import MemorySettings
from .runtime_guard_config import RuntimeGuardPolicy, runtime_guard_policy

_MISSING = object()

SELF_LEARNING_LIVE_POLICY_KEYS = frozenset({
    "enable_self_learning",
    "self_learning_maintenance_mode",
    "self_learning_max_skills",
    "self_learning_recommended_limit",
    "self_learning_recommended_explore_percent",
    "self_learning_merge_similarity_percent",
    "self_learning_keep_versions",
    "self_learning_cool_seconds",
    "self_learning_archive_seconds",
    "self_learning_evict_seconds",
    "memory_lesson_archive_days",
    "user_profile_dream_entry_threshold",
    "user_profile_dream_token_threshold",
})

DEPLOY_LIVE_SWITCH_KEYS = frozenset({
    "gateway_edge_identity_required", "owner_epoch_fence_enabled",
    "gateway_receipt_monthly_partitions",
    "admin_channel_identity_enabled", "audit_enabled", "auth_enabled",
    "daemon_mutate_state", "daemon_start_runners", "enable_gateway_memory_diagnostics",
    "feishu_bot_subscriptions_enabled", "feishu_cli_backend_enabled",
    "feishu_user_subscriptions_enabled", "feishu_cloud_verify_sheet_writes_enabled", "feishu_user_oauth_enabled",
    "gateway_per_user_owner_scoping", "gateway_restart_force_on_drain_timeout",
    "hard_failure_halt_enabled", "im_group_authorization_required", "im_model_cards_enabled",
    "plugin_process_sandbox", "protect_running_runtime", "terminal_block_enabled",
})
LIVE_SWITCH_KEYS = frozenset({
    "acp_bridge_enabled",
    "action_candidate_auto_execute_enabled", "agents_source_enabled", "agents_source_network_enabled",
    "anthropic_prompt_cache_enabled", "assistant_progress_updates_enabled", "auto_save_memory",
    "background_process_listen_scope_enforce", "background_process_notifications",
    "background_public_receipt_contract_enabled", "background_user_action_notice_enabled",
    "business_spaces_enabled", "capability_pack_host_verification_enabled", "capability_pack_mcp_enabled",
    "capability_pack_self_install_enabled", "command_approval_filter_enabled", "compact_recall_hint_enabled",
    "computer_use_enabled", "computer_use_observation_enabled", "conversation_method_carry_enabled",
    "conversation_terminal_tool_fold_enabled", "custom_tools_enabled", "decision_skip_records_enabled",
    "enable_capability_package_recommendations", "enable_capability_package_selection",
    "enable_file_syntax_diagnostics", "enable_gateway_restart_tool", "enable_memory_search_tool",
    "enable_model_profile_tool", "enable_plugins", "enable_self_learning", "enable_self_map",
    "enable_subagents", "enable_tools", "feishu_chat_history_enabled",
    "feishu_cloud_collaborator_authorization_enabled", "feishu_cloud_tools_enabled",
    "feishu_group_require_bot_mention", "feishu_image_input_enabled", "feishu_quoted_media_enabled",
    "feishu_quoted_text_enabled", "feishu_session_lock_enabled", "force_compact_trigger_percent",
    "foreground_unknown_auto_recover", "home_context_enabled", "im_group_shared_credentials_enabled",
    "im_progress_cards_enabled", "im_scheduled_tasks_background", "im_task_credentials_enabled",
    "im_task_delegation_enabled", "im_tool_approvals_enabled", "im_topic_aggregation_enabled",
    "llm_call_records_enabled",
    "memory_compact_remote_enabled", "memory_compact_semantic_summary_enabled", "memory_curator_enabled",
    "memory_hook_enabled", "memory_rule_notices_enabled", "memory_semantic_recall",
    "model_truncation_thinking_downgrade", "notify_delivery_enabled", "openai_compat_gateway_enabled",
    "ops_remote_update_enabled", "orchestration_git_progress_enabled", "orchestration_pending_inbox_enabled", "plugin_events_enabled", "plugin_legacy_sandbox_default",
    "plugin_self_install_enabled", "prompt_runtime_snapshots_enabled", "public_capability_packages_enabled",
    "query_zero_result_review_enabled", "reasoning_control_auto_probe", "run_task_workspace_enabled",
    "self_learning_include_background", "session_messaging_admin_enabled", "session_messaging_user_enabled",
    "session_task_admin_enabled", "shell_sandbox_boundary_facts", "shell_sandbox_hide_user_home",
    "side_questions_enabled", "skill_transfers_enabled", "stream_enabled", "subagent_activity_notices_enabled",
    "subagent_failure_auto_split_enabled", "subagent_input_media_enabled",
    "subagent_stream_activity_projection_enabled", "subagent_takeover_hint_enabled",
    "target_scope_policy_enabled", "task_progress_closeout_guidance_enabled", "technical_cutoff_continuation_enabled",
    "tool_catalog_include_examples", "tool_wait_input_reply_enabled",
    "tool_discovery_cache_pin_enabled",
    "tool_output_externalize_on_low_headroom", "tool_program_enabled", "tool_vector_search_enabled",
    "tui_follow_gateway_upgrade", "tui_mouse_capture_default", "web_terminal_enabled", "workflow_auto_dispatch_reviewers",
}) | DEPLOY_LIVE_SWITCH_KEYS

_BACKGROUND_IDLE_POLICY_KEY = "background_agent_idle_retire_hours"
_LIVE_POLICY_KEYS = SELF_LEARNING_LIVE_POLICY_KEYS | frozenset({
    _BACKGROUND_IDLE_POLICY_KEY, "feishu_login_username_policy",
})

_AUTH_KEYS = frozenset({"auth_enabled", "gateway_per_user_owner_scoping", "admin_channel_identity_enabled",
                        "gateway_edge_identity_required"})
_GUARD_KEYS = frozenset({"terminal_block_enabled", "hard_failure_halt_enabled"})
_MEMORY_KEYS = (LIVE_SWITCH_KEYS | SELF_LEARNING_LIVE_POLICY_KEYS) & frozenset(item.name for item in fields(MemorySettings))
_LOCK = threading.RLock()
_AUTH_PIPELINE_PRESENT = threading.Event()
# D-5 鉴权时效上限：已发布快照最多被热路径沿用这么久，带外编辑因此在此时限内生效；快照过半时由单个线程刷新。
LIVE_CONFIG_MAX_STALENESS_SECONDS = 1.0
# 一致读最多整轮尝试的次数：读后复核 stat 仍见来源变化就整轮重读，用尽即按刷新失败处理并保留上一版。
LIVE_CONFIG_CONSISTENT_READ_ATTEMPTS_COUNT = 3
# 单调时钟接缝：生产恒为 time.monotonic，测试可替换以验证时效界而不真实等待。
_monotonic = time.monotonic
# T5A-14：进程内写入代次：可变状态，不是常数；只增不减，每个写入作用域退出时在 _LOCK 下递增一次。
_write_epoch = 0


def _same_live_value(left: object, right: object) -> bool:
    return type(left) is type(right) and left == right


def live_switch_snapshot(config: object) -> dict[str, bool | int | str]:
    """提取配置对象上属于热刷新开关或策略的标量字段快照。"""
    snapshot: dict[str, bool | int | str] = {}
    for key in sorted(LIVE_SWITCH_KEYS | _LIVE_POLICY_KEYS):
        value = getattr(config, key, _MISSING)
        if value is not _MISSING and type(value) in (bool, int, str):
            snapshot[key] = value
    return snapshot


# LLM: 发布后绝不修改：字段只有 tuple/frozenset/MappingProxyType（私有副本）与冻结守卫对象；fresh 是加载器的私有解析结果，
#   发布后只读不写，也不交给调用方修改。version 逐来源记录 stat 身份（缺失记 None），一次引用赋值即原子发布，
#   读者要么看到整份旧快照、要么看到整份新快照。失败对象已脱离回溯，只用于按作用域重抛副本：主 YAML 失败作用于全部绑定；
#   守卫失败按守卫路径分别记在 guard_failures（只读映射），只作用于引用该路径的绑定。
# 类用途: 某个主 YAML 来源及其守卫文件的一次一致读取结果，供热路径无锁、无 stat 地判断与应用。
@dataclass(frozen=True, slots=True, eq=False)
class _LiveSnapshot:
    generation: int
    version: tuple
    fresh: AgentConfig
    file_sources: tuple
    guards: MappingProxyType
    covered: frozenset
    untrusted: frozenset
    checked_at: float
    yaml_failure: BaseException | None = None
    # 3.11 的 MappingProxyType 不可哈希（3.12 起才可哈希），dataclass 会把它当可变默认值在导入时拒绝；默认空只读映射改由工厂给。
    guard_failures: MappingProxyType = field(default_factory=lambda: MappingProxyType({}))

    # LLM: 主 YAML 失败优先，其次是按守卫路径序的首个守卫失败（与按路径分记之前的单一失败相同）；只读属性，不改变快照。
    #   供不带配置、按 path 刷新的调用方使用：任一来源失败都重抛；配置绑定改用 _binding_failure 按作用域取失败。
    # 函数用途: 返回本快照需要向调用方重抛的首个来源失败。
    @property
    def failure(self) -> BaseException | None:
        return self.yaml_failure or next(iter(self.guard_failures.values()), None)


# LLM: snapshot 只被整体替换（_publish），从不就地修改；policies 是刷新器私有的可信守卫缓存，只在持 refresh_lock 时改写。
#   refresh_lock 是该来源的单航班刷新锁，与全局 _LOCK 分离：持它可做文件 IO，持 _LOCK 时绝不做 IO、也不阻塞等待它。
#   它可重入：写入作用域内同一线程再走慢路径刷新同一来源不会自锁（自锁会让过期后的全部热路径读者排队卡死）。
# 类用途: 一个主 YAML 路径的来源状态、活绑定集合与刷新互斥。
@dataclass(eq=False)
class _FileConfigs:
    path: Path
    snapshot: _LiveSnapshot
    configs: weakref.WeakSet = field(default_factory=weakref.WeakSet)
    policies: dict = field(default_factory=dict)
    refresh_lock: threading.RLock = field(default_factory=threading.RLock)

    # LLM: 只读兼容视图，返回当前快照的私有解析结果；调用方不得修改它。
    # 函数用途: 给诊断与回归读取当前文件配置。
    @property
    def fresh(self) -> AgentConfig:
        return self.snapshot.fresh

    # LLM: 只读兼容视图，等于当前快照代次；代次只增不减。
    # 函数用途: 给诊断与回归读取当前文件代次。
    @property
    def revision(self) -> int:
        return self.snapshot.generation

    # LLM: 来源是本进程按主 YAML 路径登记的唯一状态（刷新锁、只读快照），不可也不应复制。深拷贝配置（例如工作进程池
    #   create_worker_pool 的配置快照）时共享它；拷贝上的绑定仍弱引用原配置，各读取处核对 binding.config() is config
    #   不成立，拷贝在首次热刷新时登记自己的绑定，与 S4-2 之前深拷贝出一份脱离登记的来源效果相同。
    # 函数用途: 深拷贝时返回来源本身。
    def __deepcopy__(self, memo):
        return self


@dataclass(eq=False)
class _ConfigBinding:
    config: weakref.ReferenceType
    source: _FileConfigs
    applied: dict[str, bool | int | str]
    guard_applied: dict[str, bool]
    raw_path: str | Path
    settled_revision: int | None = None
    published_provenance: dict | None = None
    # 未安定时被覆盖挡住的文件键，以及计算它们时的快照代次；热路径据此无锁判断是否需要重新应用。
    pending: tuple = ()
    pending_revision: int | None = None
    # 守卫最近一次对齐的快照代次与当时的策略对象；对象被外部替换即视为未对齐。
    guard_revision: int | None = None
    guard_policy: object = None


# 来源字典的公开键值不变；replace 保留本进程来源对象，下一份配置可继承原文件基线。
# 基线放在实例属性，不参与 JSON/asdict 的字典项，也不引用配置对象。
class _ConfigSources(dict):
    pass


# AgentConfig 不可哈希：WeakSet 保存身份绑定，配置对象仅被 weakref 引用。
# 绑定不是 dataclass 字段，replace 得到的副本必须单独注册；最后一个配置释放后，整组缓存也释放。
_FILES: weakref.WeakValueDictionary[Path, _FileConfigs] = weakref.WeakValueDictionary()


# LLM: 仅登记真实文件配置；空路径的 managed owner 不参与，内部绑定不被 replace 复制；不写文件。首次加载在 _LOCK 之外完成。
# 函数用途: 将一个配置副本加入同源文件的弱引用组，保留每个字段上次采用的文件值。
def register_live_config(config) -> None:
    source = _preload(config)
    with _LOCK:
        _register(config, source)


# LLM: 不持 _LOCK 调用；已有绑定直接复用其来源（不 resolve、不 stat）；否则 resolve 路径，仅在本进程首次遇到该路径时
#   做一次一致读。返回强引用，调用方持有到登记完成，弱值表才不会立即回收新来源；首次读失败直接抛出。
#   T5A-14：首次读在 _LOCK 之外，读完到登记之间可能有写入作用域整段结束（它只遍历已登记的来源，看不到这一份）。
#   读前在 _LOCK 下记下写入代次，登记时（同一把 _LOCK 下）代次已变就把新来源的快照标为立即过期：首次使用时阻塞
#   一致重读，拿到写后（回滚时恢复后）的字节，不再在半个时效界内沿用读前的旧值。代次未变时照旧直接沿用。
# 函数用途: 在锁外取得配置所属的文件来源，必要时完成首次加载。
def _preload(config) -> _FileConfigs | None:
    raw_path = getattr(config, "config_path", "")
    if not isinstance(config, AgentConfig) or not isinstance(raw_path, (str, Path)) or not raw_path:
        return None
    binding = getattr(config, "_live_switch_binding", None)
    if isinstance(binding, _ConfigBinding) and binding.config() is config and binding.raw_path == raw_path:
        return binding.source
    path = Path(raw_path).expanduser().resolve()
    with _LOCK:
        source = _FILES.get(path)
        epoch = _write_epoch
    if source is not None:
        return source
    policy = config.runtime_guard_policy
    guards = {Path(policy.source_path)} if isinstance(policy, RuntimeGuardPolicy) and policy.source_path else set()
    policies: dict = {}
    snapshot = _read_sources(path, None, policies, guards, force=True)
    with _LOCK:
        source = _FILES.get(path)
        if source is None:
            if _write_epoch != epoch:
                snapshot = replace(snapshot, checked_at=float("-inf"))
            _FILES[path] = source = _FileConfigs(path, snapshot, policies=policies)
    return source


# LLM: 调用方持有模块锁，且已在锁外经 _preload 取得 source；这里不做任何文件 IO。
#   用文件值建立三方基线，不把已有 owner 覆盖误当作文件默认。
# 函数用途: 取得或创建配置对象的独立身份绑定。
def _register(config, source) -> _ConfigBinding | None:
    raw_path = getattr(config, "config_path", "")
    if not isinstance(config, AgentConfig) or not isinstance(raw_path, (str, Path)) or not raw_path:
        return None
    binding = getattr(config, "_live_switch_binding", None)
    if isinstance(binding, _ConfigBinding) and binding.config() is config and binding.raw_path == raw_path:
        return binding
    if source is None:
        return None
    path = source.path
    policy = config.runtime_guard_policy
    provenance = config.config_sources
    inherited = isinstance(provenance, _ConfigSources) and getattr(provenance, "path", None) == path
    applied = dict(provenance.applied) if inherited else live_switch_snapshot(source.snapshot.fresh)
    guard_applied = dict(provenance.guard_applied) if inherited and provenance.guard_applied else (
        {key: getattr(policy, key) for key in _GUARD_KEYS} if isinstance(policy, RuntimeGuardPolicy) else {}
    )
    binding = _ConfigBinding(weakref.ref(config), source, applied, guard_applied, raw_path)
    _publish_provenance(config, binding)
    source.configs.add(binding)
    config._live_switch_binding = binding
    return binding


# LLM: 每次发布独立、只含不可变键值对的基线；延迟注册的 replace 副本保留克隆时那一代，不受父配置后续刷新污染。
# 函数用途: 更新配置的进程内来源元数据，公开来源字典内容不变。
def _publish_provenance(config, binding) -> None:
    applied = tuple(binding.applied.items())
    guard_applied = tuple(binding.guard_applied.items())
    previous = config.config_sources
    if (isinstance(previous, _ConfigSources) and getattr(previous, "path", None) == binding.source.path
            and previous.applied == applied and previous.guard_applied == guard_applied):
        binding.published_provenance = previous
        return
    provenance = _ConfigSources(previous)
    provenance.path = binding.source.path
    provenance.applied = applied
    provenance.guard_applied = guard_applied
    config.config_sources = provenance
    binding.published_provenance = provenance


# LLM: AuthManager 构造时声明本进程具备认证流水线；不创建 middleware，不增加身份或写权限。
# 函数用途: 允许随后刷新已校验的认证开关。
def note_auth_pipeline_present() -> None:
    with _LOCK:
        _AUTH_PIPELINE_PRESENT.set()


def _load_file_generation(path: Path, signature: tuple) -> tuple[AgentConfig, tuple]:
    fresh = load_config(path)
    if cache_stat_signature(path.stat()) != signature:
        raise OSError("config generation changed during read")
    return fresh, signature


# LLM: 只 stat 一次，不读内容。缺失记 None 且视为可信：出现必改签名，不存在同一时间片内的内容漂移；其它错误转成
#   ("unreadable", 类型名) 标记并带回异常，签名比较只看第一项。mtime 未出 2 s 窗口即不可信，下次刷新必须重读。
# 函数用途: 取得一个来源的代次签名、可信与否及 stat 失败。
def _stat_stamp(item: Path) -> tuple:
    try:
        stat = item.stat()
    except FileNotFoundError:
        return None, True, None
    except OSError as error:
        return ("unreadable", type(error).__name__), False, error
    return cache_stat_signature(stat), cache_entry_trustworthy(stat.st_mtime_ns), None


# LLM: 不持 _LOCK。仅当上一版成功、签名相同且上一版可信时复用解析结果；失败时保留上一版 fresh，无上一版则抛出。
# 函数用途: 按需重读主 YAML，返回 (fresh, 失败, 是否真的读过)。
def _read_yaml(path: Path, previous: _LiveSnapshot | None, stamp: tuple, *, force: bool) -> tuple:
    signature, trusted, error = stamp
    if (error is None and not force and trusted and previous is not None and previous.yaml_failure is None
            and previous.version[0][1] == signature and path not in previous.untrusted):
        return previous.fresh, None, False
    if error is not None:
        if previous is None:
            raise error
        return previous.fresh, error, False
    try:
        return load_config(path), None, True
    except Exception as failure:
        if previous is None:
            raise
        return previous.fresh, failure, True


# LLM: 调用方持该来源刷新锁（或正在首次加载）；policies 只缓存可信读取，失败与不可信结果一律移出缓存。
#   失败时沿用上一版快照里该路径的策略（无则 None），由快照记录失败并对受影响作用域重抛。
# 函数用途: 按需重读一个守卫文件，返回 (策略, 失败, 是否真的读过)。
def _read_guard(item: Path, previous: _LiveSnapshot | None, policies: dict, stamp: tuple, *, force: bool) -> tuple:
    signature, trusted, error = stamp
    kept = previous.guards.get(item) if previous is not None else None
    if error is not None:
        policies.pop(item, None)
        return kept, error, False
    cached = policies.get(item)
    if not force and trusted and cached is not None and cached[0] == signature:
        return cached[1], None, False
    try:
        policy = runtime_guard_policy(item, home_root=item.parent.parent)
    except Exception as failure:
        policies.pop(item, None)
        return kept, failure, True
    if trusted:
        policies[item] = (signature, policy)
    else:
        policies.pop(item, None)
    return policy, None, True


# LLM: 复制异常类型、参数与属性，不带回溯、上下文或原对象，避免钉住刷新帧和旧快照；无法复制时退为固定 OSError。
# 函数用途: 生成可以安全记入快照、也可以每次重抛的失败副本。
def _clone_error(error: BaseException) -> BaseException:
    try:
        clone = copy(error)
    except Exception:
        return OSError("live config source unavailable")
    return clone if isinstance(clone, BaseException) else OSError("live config source unavailable")


# LLM: 不持 _LOCK；调用方持该来源刷新锁或正在首次加载。先 stat 全部来源，只重读变化、不可信或强制的来源，读后再 stat
#   全部来源，任何签名变化都整轮重读，确保发布的是同一时刻的组合。无变化时不读也不复核（每来源一次 stat）。
#   主 YAML 失败保留上一版 fresh，守卫失败保留该路径上一版策略并按路径分别记录；无上一版的主 YAML 失败直接抛出。
#   代次只在内容变化（重读主 YAML、守卫策略或覆盖集合变化）时前进；checked_at 取成功一轮开始前的时钟。
# 函数用途: 对主 YAML 与守卫文件做一致读取，组成新的不可变快照。
def _read_sources(path: Path, previous: _LiveSnapshot | None, policies: dict, guard_paths, *,
                  force: bool) -> _LiveSnapshot:
    order = (path, *sorted(guard_paths, key=str))
    for _attempt in range(LIVE_CONFIG_CONSISTENT_READ_ATTEMPTS_COUNT):
        started = _monotonic()
        stamps = {item: _stat_stamp(item) for item in order}
        fresh, yaml_failure, read = _read_yaml(path, previous, stamps[path], force=force)
        guards, guard_failures = {}, {}
        for item in order[1:]:
            policy, failure, guard_read = _read_guard(item, previous, policies, stamps[item], force=force)
            read = read or guard_read
            if failure is not None:
                guard_failures[item] = failure
            if policy is not None:
                guards[item] = policy
        if not read or all(_stat_stamp(item)[0] == stamps[item][0] for item in order):
            break
    else:
        if previous is None:
            raise OSError("config generation changed during read")
        fresh, guards = previous.fresh, {item: previous.guards[item] for item in order[1:] if item in previous.guards}
        yaml_failure, guard_failures = OSError("config generation changed during read"), {}
    changed = (previous is None or fresh is not previous.fresh or guards.keys() != previous.guards.keys()
               or any(policy != previous.guards[item] for item, policy in guards.items()))
    reused = previous is not None and fresh is previous.fresh
    return _LiveSnapshot(
        generation=(previous.generation if previous is not None else 0) + (1 if changed else 0),
        version=tuple((item, stamps[item][0]) for item in order),
        fresh=fresh,
        file_sources=previous.file_sources if reused else (
            MappingProxyType({}), *(MappingProxyType(dict(layer)) for layer in fresh.config_layers)),
        guards=MappingProxyType(guards),
        covered=frozenset(order[1:]),
        untrusted=frozenset(item for item in order if not stamps[item][1]),
        checked_at=started,
        yaml_failure=_clone_error(yaml_failure) if yaml_failure is not None else None,
        guard_failures=MappingProxyType({item: _clone_error(error) for item, error in guard_failures.items()}),
    )


# LLM: 唯一发布点：一次引用赋值替换整份快照，读者无需加锁。S5-3：快照代次前进（YAML 或守卫内容有变）或失败状态翻转
#   （主 YAML 或任一守卫路径的读失败出现或恢复，受影响作用域的认证据此失败关闭或恢复；守卫失败按路径分作用域，
#   失败路径集合变化即翻转）时，先发布、后递增进程级撤销代次，让已建流的 SSE 下一帧就重做完整授权。不区分哪些键与
#   认证相关：内容变更很少，多一次复核比漏掉一次撤权便宜。仅刷新检查时刻的重发布（代次与失败状态都不变）不递增。
# 函数用途: 原子发布某来源的新快照，内容或失败状态变化时递增撤销代次。
def _publish(source: _FileConfigs, snapshot: _LiveSnapshot) -> None:
    previous = source.snapshot
    source.snapshot = snapshot
    if (previous is None or snapshot.generation != previous.generation
            or (snapshot.yaml_failure is None) != (previous.yaml_failure is None)
            or snapshot.guard_failures.keys() != previous.guard_failures.keys()):
        from ..auth.epoch import bump_auth_epoch

        bump_auth_epoch()


# LLM: 调用方持有 _LOCK（遍历弱集合需要与登记互斥）；只读配置对象上的守卫来源路径，不做 IO。
# 函数用途: 收集同源活绑定当前引用的全部守卫文件路径。
def _live_guard_paths(source: _FileConfigs) -> frozenset:
    paths = set()
    for registered in tuple(source.configs):
        candidate = registered.config()
        policy = getattr(candidate, "runtime_guard_policy", None) if candidate is not None else None
        if isinstance(policy, RuntimeGuardPolicy) and policy.source_path:
            paths.add(Path(policy.source_path))
    return frozenset(paths)


# LLM: 不持 _LOCK 调用。快照未过半个时效界且覆盖所需守卫时直接返回；过半但未超 D-5 上限时只让非阻塞抢到刷新锁的
#   一个线程重读，其余继续用当前快照；超过上限、缺守卫覆盖或 force 时排队等待，拿到锁后先复核是否已被别人刷新，
#   因此 N 个并发线程只触发一次读取。读失败也发布（带失败记录），同样受时效界约束，不会让每次调用都重读。
# 函数用途: 返回某来源在时效界内可用的快照，必要时单航班刷新。
def _usable_snapshot(source: _FileConfigs, needed: frozenset, *, force: bool = False) -> _LiveSnapshot:
    acquired = False
    if not force:
        snapshot = source.snapshot
        if needed <= snapshot.covered:
            age = _monotonic() - snapshot.checked_at
            if age < LIVE_CONFIG_MAX_STALENESS_SECONDS / 2:
                return snapshot
            if age < LIVE_CONFIG_MAX_STALENESS_SECONDS:
                acquired = source.refresh_lock.acquire(blocking=False)
                if not acquired:
                    return snapshot
    if not acquired:
        source.refresh_lock.acquire()
    try:
        snapshot = source.snapshot
        if (not force and needed <= snapshot.covered
                and _monotonic() - snapshot.checked_at < LIVE_CONFIG_MAX_STALENESS_SECONDS / 2):
            return snapshot
        with _LOCK:
            needed = needed | _live_guard_paths(source)
        snapshot = _read_sources(source.path, snapshot, source.policies, needed, force=force)
        _publish(source, snapshot)
        return snapshot
    finally:
        source.refresh_lock.release()


# LLM: 绑定来源走时效界内的快照，锁外刷新；未绑定的 MY_AGENT_CONFIG 路径无缓存，锁外直接一致读。所绑定来源失败重抛副本，
#   解析诊断有 error 时仍按原语义失败关闭；_LOCK 只用于登记与读取覆盖基线，不做 IO。
# 函数用途: 读取此配置绑定的提取值和文件代次。保留宿主覆盖，无须遍历其它配置副本。
def read_live_curator_config(config: object | None) -> tuple[bool, str, tuple]:
    """读取此配置绑定的提取值和文件代次。保留宿主覆盖，无须遍历其它配置副本。"""
    from .user_config_capability import user_config_path

    raw_path = getattr(config, "config_path", None)
    bound_path = Path(raw_path).expanduser().resolve() if raw_path else None
    path = user_config_path(config) or bound_path
    if path is None:
        enabled = getattr(config, "memory_curator_enabled", True)
        profile = getattr(config, "memory_curator_model_profile", "")
        signature = ()
    else:
        path = path.resolve()
        own = _preload(config) if path == bound_path else None
        with _LOCK:
            binding = _register(config, own) if path == bound_path else None
            source = binding.source if binding is not None else _FILES.get(path)
        if source is None:
            fresh, signature = _load_file_generation(path, cache_stat_signature(path.stat()))
        else:
            snapshot = _usable_snapshot(source, frozenset())
            failure = _binding_failure(config, snapshot) if binding is not None else snapshot.yaml_failure
            if failure is not None:
                raise _clone_error(failure)
            fresh, signature = snapshot.fresh, snapshot.version[0][1]
        if any(item.severity == "error" for item in fresh.config_parse_diagnostics):
            raise ValueError("curator configuration has parse errors")
        enabled = fresh.memory_curator_enabled
        profile = fresh.memory_curator_model_profile
        if binding is not None:
            key = "memory_curator_enabled"
            with _LOCK:
                current = getattr(config, key)
                if (config.config_sources.get(key, {}) not in ({}, *fresh.config_layers)
                        or not _same_live_value(current, binding.applied.get(key, _MISSING))):
                    enabled = current
    if type(enabled) is not bool or not isinstance(profile, str):
        raise ValueError("invalid curator extraction settings")
    return enabled, profile.strip(), signature


class BackgroundAgentIdlePolicyUnavailable(ValueError):
    """本次退役策略来源未知，维护不能据此退役身份。"""


# LLM: 读快照（锁外单航班刷新），主 YAML 失败重抛副本；解析诊断有 error 时按原语义失败关闭；_LOCK 只用于登记与读取覆盖基线。
# 函数用途: 读取当前宿主的退役策略，保留显式的作用域覆盖。
def read_live_background_agent_idle_retire_hours(config: AgentConfig) -> int:
    """读取当前宿主的退役策略，保留显式的作用域覆盖。"""
    if failure := getattr(config, "_background_agent_idle_policy_failure", ""):
        raise BackgroundAgentIdlePolicyUnavailable(f"background agent idle retirement policy unavailable: {failure}")
    key = _BACKGROUND_IDLE_POLICY_KEY
    own = _preload(config)
    with _LOCK:
        binding = _register(config, own)
        if binding is None:
            return config.background_agent_idle_retire_hours
    snapshot = _usable_snapshot(binding.source, frozenset())
    if snapshot.yaml_failure is not None:
        raise _clone_error(snapshot.yaml_failure)
    fresh = snapshot.fresh
    if any(item.severity == "error" for item in fresh.config_parse_diagnostics):
        raise BackgroundAgentIdlePolicyUnavailable("background agent idle retirement configuration has parse errors")
    with _LOCK:
        current = config.background_agent_idle_retire_hours
        if (config.config_sources.get(key, {}) in ({}, *fresh.config_layers)
                and _same_live_value(current, binding.applied[key])):
            return fresh.background_agent_idle_retire_hours
        return current


# LLM: 热路径：不可登记的配置（None，如生产 Gateway 的 AuthManager；空路径的 managed owner）与 _register 同判据立即返回；
#   快照未过半个时效界且本绑定已对齐当前代次时，不取任何锁、不 stat、不解析，直接返回（来源失败则按作用域重抛副本：
#   主 YAML 失败对全部绑定、守卫失败只对引用该守卫路径的绑定，认证调用方因此拒绝）。其余情况走慢路径；force 与 path
#   一律走慢路径并同步重读，只给 path 时任一来源失败都重抛。返回值是本次实际应用到同源各副本的变化键。
# 函数用途: 把最新文件开关与闭环策略应用到所有已注册副本，并返回实际变化的键。
def refresh_live_switches(config=None, *, path=None, force=False) -> frozenset[str]:
    if path is None:
        raw_path = getattr(config, "config_path", "")
        if not isinstance(config, AgentConfig) or not isinstance(raw_path, (str, Path)) or not raw_path:
            return frozenset()
        binding = getattr(config, "_live_switch_binding", None)
        if (not force and isinstance(binding, _ConfigBinding) and binding.config() is config
                and binding.raw_path == raw_path):
            snapshot = binding.source.snapshot
            if (_monotonic() - snapshot.checked_at < LIVE_CONFIG_MAX_STALENESS_SECONDS / 2
                    and _binding_current(config, binding, snapshot)):
                failure = _binding_failure(config, snapshot)
                if failure is not None:
                    raise _clone_error(failure)
                return frozenset()
    return _refresh_slow(config, path, force)


def refresh_live_config(config) -> bool:
    """同步重读真实绑定的来源，只更新此配置对象。"""
    with _LOCK:
        binding = getattr(config, "_live_switch_binding", None)
        if (not isinstance(binding, _ConfigBinding) or binding.config() is not config
                or binding.raw_path != config.config_path):
            return False
        source = binding.source
    _usable_snapshot(source, frozenset(), force=True)
    with _LOCK:
        if getattr(config, "_live_switch_binding", None) is not binding or config.config_path != binding.raw_path:
            return False
        # 等锁期间可能已发布更新的代次，只采用当前快照。
        snapshot = source.snapshot
        if (_binding_failure(config, snapshot) is not None
                or any(item.severity == "error" for item in snapshot.fresh.config_parse_diagnostics)):
            return False
        changed = set()
        _apply_binding(config, binding, snapshot, {}, force=True, changed=changed)
        return bool(changed)


# LLM: 纯读、无锁、无 IO；与 _apply_snapshot 判定一致：守卫对象与代次、来源元数据身份都未变，且开关已安定，
#   或未安定键当前仍被覆盖挡住（来源不是文件层或值已偏离基线）。并发应用期间读到旧值只等价于“早一步调用”。
# 函数用途: 判断某绑定在给定快照下是否已无事可做。
def _binding_current(config, binding: _ConfigBinding, snapshot: _LiveSnapshot) -> bool:
    generation = snapshot.generation
    sources = config.config_sources
    if (binding.guard_revision != generation or config.runtime_guard_policy is not binding.guard_policy
            or sources is not binding.published_provenance):
        return False
    if binding.settled_revision == generation:
        return True
    if binding.pending_revision != generation:
        return False
    applied = binding.applied
    return not any(
        sources.get(key, {}) in snapshot.file_sources
        and _same_live_value(getattr(config, key, _MISSING), applied.get(key, _MISSING))
        for key in binding.pending)


# LLM: 纯读、无锁、无 IO；常态（快照无任何失败）只读两个字段。主 YAML 失败作用于全部绑定；守卫失败只作用于引用该守卫
#   路径的绑定，同一主 YAML 的其它绑定照常返回自己的结果（一个 owner 的守卫文件坏了不连坐其它 owner 的认证）。
# 函数用途: 返回某配置绑定在给定快照下需要重抛的来源失败。
def _binding_failure(config, snapshot: _LiveSnapshot) -> BaseException | None:
    if snapshot.yaml_failure is not None or not snapshot.guard_failures:
        return snapshot.yaml_failure
    policy = config.runtime_guard_policy
    if not isinstance(policy, RuntimeGuardPolicy) or not policy.source_path:
        return None
    return snapshot.guard_failures.get(Path(policy.source_path))


# LLM: 慢路径：锁外解析路径与首次加载；短暂持 _LOCK 登记并取得需覆盖的守卫路径；锁外单航班刷新；最后持 _LOCK 只做应用。
#   path 与 config 同给时沿原语义：登记 config，刷新 path 指向的来源。config 的绑定就在该来源上时按它的作用域重抛失败，
#   否则（只给 path）任一来源失败都重抛。
# 函数用途: 热路径未命中时，按需刷新快照并应用到同源全部副本。
def _refresh_slow(config, path, force) -> frozenset[str]:
    own = _preload(config) if config is not None else None
    target = Path(path).expanduser().resolve() if path is not None else None
    with _LOCK:
        binding = _register(config, own) if config is not None else None
        if target is not None:
            source = _FILES.get(target)
        else:
            source = binding.source if binding is not None else None
        if source is None:
            return frozenset()
        needed = _live_guard_paths(source)
    _usable_snapshot(source, needed, force=force)
    with _LOCK:
        return _apply_snapshot(source, force=force,
                               scope=config if binding is not None and binding.source is source else None)


# LLM: 调用方持有 _LOCK；只把当前已发布快照套用到全部活绑定，不做文件 IO；未安定绑定照旧每次重核覆盖。
#   热路径只凭代次与来源元数据身份无锁放行，所以每个绑定先发布来源元数据、后记安定与守卫代次：先记代次会让读者在新代次下
#   拿到旧基线提前返回，随后 replace 出的副本把新值当局部覆盖冻结。应用或守卫刷新抛错时不记代次，来源元数据照常在
#   finally 发布。守卫缓存只在完整扫描且主 YAML 无失败的一轮之后、并能非阻塞拿到刷新锁时退役（不在 _LOCK 下等待刷新锁；
#   无关守卫路径的失败不阻止退役）。有效部分全部应用并发布来源元数据之后，才对失败作用域重抛副本：scope 是调用方配置时
#   只抛主 YAML 失败或它自己守卫路径的失败，scope 为 None（只给 path 的刷新）时任一来源失败都抛。
# 函数用途: 把最新快照应用到同源所有已注册副本，并返回实际变化的键。
def _apply_snapshot(source: _FileConfigs, *, force: bool, scope=None) -> frozenset[str]:
    snapshot = source.snapshot
    changed = set()
    checked_policies = {}
    for registered in tuple(source.configs):
        candidate = registered.config()
        if candidate is None:
            continue
        _apply_binding(candidate, registered, snapshot, checked_policies, force=force, changed=changed)
    # 完整成功扫描才退役已无活绑定使用的守卫快照；常态只比较大小，不遍历缓存。
    if (snapshot.yaml_failure is None and len(source.policies) > len(checked_policies)
            and source.refresh_lock.acquire(blocking=False)):
        try:
            for stale_path in source.policies.keys() - checked_policies.keys():
                del source.policies[stale_path]
        finally:
            source.refresh_lock.release()
    failure = _binding_failure(scope, snapshot) if scope is not None else snapshot.failure
    if failure is not None:
        raise _clone_error(failure)
    return frozenset(changed)


def _apply_binding(config, binding: _ConfigBinding, snapshot: _LiveSnapshot, checked_policies: dict, *,
                   force: bool, changed: set[str]) -> None:
    """持 _LOCK 应用一个绑定，先发布来源元数据，再确认代次。"""
    apply_switches = force or binding.settled_revision != snapshot.generation
    guard_before = binding.guard_applied.copy()
    try:
        if apply_switches:
            # 应用过程中，热路径不能将新值误判成局部覆盖并提前放行。
            binding.pending_revision = None
            changed.update(_apply_switches(config, binding, snapshot.fresh))
        guard_changed, aligned = _refresh_guard(config, binding, checked_policies, snapshot)
        changed.update(guard_changed)
    finally:
        # 策略加载失败也要保留已采用的 YAML 基线。
        if (apply_switches or guard_before != binding.guard_applied
                or config.config_sources is not binding.published_provenance):
            _publish_provenance(config, binding)
    if apply_switches:
        _settle(binding, snapshot)
    if aligned is not _MISSING:
        binding.guard_revision, binding.guard_policy = snapshot.generation, aligned


# LLM: 调用方持有 _LOCK；安定判定与原实现一致（全部文件基线都已采用）；未安定时记下仍待采用的键供热路径无锁复核。
# 函数用途: 记录绑定对当前快照的安定状态。
def _settle(binding: _ConfigBinding, snapshot: _LiveSnapshot) -> None:
    fresh = snapshot.fresh
    settled = all(_same_live_value(previous, getattr(fresh, key, _MISSING)) for key, previous in binding.applied.items())
    binding.settled_revision = snapshot.generation if settled else None
    binding.pending = () if settled else tuple(
        key for key, previous in binding.applied.items()
        if (value := getattr(fresh, key, _MISSING)) is not _MISSING and not _same_live_value(previous, value))
    binding.pending_revision = snapshot.generation


# LLM: 认证与边缘身份开关作为一组校验，既核新文件，也核 owner 覆盖后的实际组合；错误仅投影固定原因，不回显凭据。
# 函数用途: 拒绝不安全的认证变化，并返回去重用的告警。
def _auth_warning(fresh, candidate) -> str | None:
    from ..auth.configuration import AuthConfigurationError, validate_gateway_auth_configuration

    try:
        validate_gateway_auth_configuration(fresh)
        validate_gateway_auth_configuration(candidate)
    except AuthConfigurationError as exc:
        return f"live config auth update rejected: {exc.reason_code}"
    if not _AUTH_PIPELINE_PRESENT.is_set():
        return "live config auth update rejected: auth_pipeline_missing"
    return None


# LLM: 来源归属和值基线共同决定刷新；显式作用域覆盖不推进基线，同值及反向切换也不会丢覆盖。
# 函数用途: 应用 agent 家族开关，必要时按原入口校验 Memory 镜像。
def _apply_switches(config, binding, fresh) -> set[str]:
    file_sources = ({}, *fresh.config_layers)
    updates = {
        key: fresh_value for key, previous in binding.applied.items()
        if config.config_sources.get(key, {}) in file_sources
        and _same_live_value(getattr(config, key, _MISSING), previous)
        and (fresh_value := getattr(fresh, key, _MISSING)) is not _MISSING
        and not _same_live_value(fresh_value, previous)
    }
    if any(not _same_live_value(getattr(config, key, _MISSING), updates.get(key, getattr(config, key, _MISSING))) for key in _AUTH_KEYS):
        candidate = copy(config)
        for key in _AUTH_KEYS & updates.keys():
            setattr(candidate, key, updates[key])
        warning = _auth_warning(fresh, candidate)
        if warning is not None:
            if warning not in config.config_warnings:
                config.config_warnings = [*config.config_warnings, warning]
            updates = {key: value for key, value in updates.items() if key not in _AUTH_KEYS}
    changed = set()
    for key, value in updates.items():
        # 局部来源或值在准备阶段变化时不提交，也不为未变化字段制造覆盖写入。
        if (config.config_sources.get(key, {}) not in file_sources
                or not _same_live_value(getattr(config, key, _MISSING), binding.applied[key])):
            continue
        setattr(config, key, value)
        binding.applied[key] = value
        changed.add(key)
    if changed & _MEMORY_KEYS:
        # 原归一器会写全部 Memory 字段；在独立浅副本上运行，只采用本次变更的实时 Memory 字段及诊断。
        changed_memory = changed & _MEMORY_KEYS
        normalized = copy(config)
        normalize_agent_memory_config(normalized)
        for key in changed_memory:
            setattr(config, key, getattr(normalized, key))
        fresh_warnings = [
            item for item in getattr(fresh, "memory_config_warnings", ())
            if isinstance(item, dict) and item.get("field_name") in changed_memory
        ]
        merged_warnings = list(normalized.memory_config_warnings)
        for item in fresh_warnings:
            if item not in merged_warnings:
                merged_warnings.append(item)
        config.memory_config_warnings = merged_warnings
    return changed


# LLM: 调用方持有 _LOCK；只读已发布快照中的守卫策略，不做 stat 或解析。快照未覆盖该路径（策略刚被替换）时不对齐，
#   留待下一次慢路径补读；该路径读失败且无上一版时保留配置现值、只对齐（失败由快照按作用域重抛）。数字预算保持原快照，
#   不从 YAML 猜宿主根。guard_applied 在此更新（来源元数据携带它）；守卫代次不在此写入：返回对齐到的策略对象（未对齐为
#   _MISSING），由调用方在发布来源元数据之后连同代次一起记下。
# 函数用途: 将两个守卫 bool 的新快照交给配置消费者，返回变化键与该绑定可对齐的守卫策略。
def _refresh_guard(config, binding, checked, snapshot) -> tuple[set[str], object]:
    policy = config.runtime_guard_policy
    if not isinstance(policy, RuntimeGuardPolicy) or not policy.source_path:
        return set(), policy
    path = Path(policy.source_path)
    if path not in snapshot.covered:
        return set(), _MISSING
    if path not in checked:
        checked[path] = snapshot.guards.get(path)
    fresh = checked[path]
    if fresh is None:
        return set(), policy
    updates = {
        key: getattr(fresh, key) for key in _GUARD_KEYS
        if getattr(policy, key) == binding.guard_applied.get(key, getattr(policy, key))
    }
    changed = {key for key, value in updates.items() if getattr(policy, key) != value}
    if changed:
        replacement = replace(policy, **updates)
        for name in ("_source_path", "_loaded_at", "_configured_fields"):
            object.__setattr__(replacement, name, getattr(fresh, name))
        config.runtime_guard_policy = replacement
    binding.guard_applied.update(updates)
    return changed, config.runtime_guard_policy


# LLM: 持 _LOCK 只取来源引用与守卫路径集合，路径 resolve 在锁外。受影响规则：主 YAML 路径命中写入目标，或该来源活绑定
#   引用的、快照已覆盖的任一守卫路径命中写入目标。按路径排序，写入作用域入口据此按序取刷新锁，退出时按同一规则复查；
#   退出复查传入已持有的来源，它们在取快照引用时就跳过，不再为它们 resolve 守卫路径。
# 函数用途: 收集一组写入目标此刻影响到的已登记来源（held 中的除外）。
def _write_scope_sources(targets, held=()) -> list:
    with _LOCK:
        candidates = [(source, _live_guard_paths(source) | source.snapshot.covered)
                      for source in list(_FILES.values()) if source not in held]
    return sorted(
        (source for source, guards in candidates
         if source.path in targets or any(item.expanduser().resolve() in targets for item in guards)),
        key=lambda source: str(source.path))


# LLM: T5A-14：写入作用域退出时调用，此时写入（含回滚）已落盘；在 _LOCK 下递增，与首次加载的读前记录、登记时复核互斥。
# 函数用途: 递增进程内写入代次。
def _bump_write_epoch() -> None:
    global _write_epoch
    with _LOCK:
        _write_epoch += 1


# LLM: 调用方已持有该来源的刷新锁（写入作用域退出时）；IO 在 _LOCK 之外，_LOCK 只用于读取活守卫路径。强制一致重读并发布；
#   任何失败（含 KeyboardInterrupt 等非 Exception）都只把快照标为立即过期，不改变写入结果。刷新锁无论如何都释放；
#   非 Exception 的失败返回给调用方，由它在全部刷新锁释放之后重抛。
# 函数用途: 写入作用域退出时重新发布一个已持锁的来源并释放它的刷新锁。
def _republish_and_release(source: _FileConfigs) -> BaseException | None:
    try:
        with _LOCK:
            needed = _live_guard_paths(source)
        _publish(source, _read_sources(source.path, source.snapshot, source.policies, needed, force=True))
    except BaseException as error:
        _publish(source, replace(source.snapshot, checked_at=float("-inf")))
        if not isinstance(error, Exception):
            return error
    finally:
        source.refresh_lock.release()
    return None


# LLM: 进程内写入口专用（参数中心事务、部署策略写入）：必须在文件锁之内、_LOCK 之外进入；按路径排序获取受影响来源的
#   刷新锁，写盘、回读与回滚期间并发刷新看不到半写的多文件状态。退出（含异常）时持锁强制一致重读并发布快照，
#   因此写入口返回前新值已对本进程热路径可见；发布出错只把快照标为立即过期，不改变写入结果。每把刷新锁无论如何都释放，
#   KeyboardInterrupt 等非 Exception 失败也先兜底发布，全部锁释放之后才重抛其中第一个。持有的来源发布完毕后按入口同一
#   规则重新收集：作用域期间才首次加载（另一线程 _preload 可能读到旧字节或随后回滚的候选字节）或才变为受影响的来源，
#   逐个阻塞取刷新锁、强制重读发布、释放，从不同时持两把刷新锁。重新收集之前先递增写入代次（T5A-14）：读得更早、
#   登记晚于这次收集的首次加载据此把自己的快照标为立即过期。刷新器与热路径从不拿文件锁，锁序恒为
#   文件锁 → 刷新锁 → _LOCK。不直接改配置对象：各副本在下一次热路径调用时应用并得到变化键。
#   Q-24：受影响的路径以一个序列传入（不用可变位置参数）。
# 函数用途: 让配置或守卫文件的进程内写入在写入口返回前就发布为新快照。
@contextmanager
def live_config_write_scope(paths):
    targets = {Path(item).expanduser().resolve() for item in paths}
    affected = _write_scope_sources(targets)
    held = []
    try:
        for source in affected:
            source.refresh_lock.acquire()
            held.append(source)
        yield
    finally:
        interrupts = [_republish_and_release(source) for source in held]
        _bump_write_epoch()
        for source in _write_scope_sources(targets, held):
            source.refresh_lock.acquire()
            interrupts.append(_republish_and_release(source))
        for error in interrupts:
            if error is not None:
                raise error
