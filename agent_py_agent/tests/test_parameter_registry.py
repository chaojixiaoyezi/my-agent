# LLM: 用户、部署和模型档案严格分域；脱敏不是修改部署凭据的授权。
# 模块用途: 验证参数目录完整性、说明、层级与安全边界。
"""参数中心登记表（2026-09-27）：每个 AgentConfig 字段一条，说明取自随包 YAML 注释，安全等级结构化判定。

锁定：登记表覆盖全部字段；凭据、权限、身份、路径、外部地址、会运行代码的设置、执行权威链与内部元数据不可由模型改；
普通节奏/预算/上限参数可改；显式白名单（飞书凭据）可改但脱敏；搜索先按键名再按说明。
说明先取键正上方注释、没有再取行尾注释（引号里的 # 不算）；说明为空的参数只能留在带原因的基线名单里。
推理强度登记了派生规则：当前模型不支持调节时如实说“不改变请求”，修改回执按新值给出同一结果。
"""
from __future__ import annotations

import json
from collections import Counter
from dataclasses import fields, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.reasoning_control import (
    describe_reasoning_effect,
    resolved_reasoning_control,
)
from agent_py_agent.agent.conversation.compact_threshold_policy import resolve_thread_compact_policy
from agent_py_agent.agent.gateway_parts.settings_control_service import _all_line, _search, _show
from agent_py_agent.agent.settings import parameter_changes as changes
from agent_py_agent.agent.settings.config import AgentConfig, load_config
from agent_py_agent.agent.settings.config_io import yaml_trailing_comment
from agent_py_agent.agent.settings.deployment_policy import (
    RuntimeGuardPolicy,
    load_deployment_policy,
)
from agent_py_agent.agent.settings.parameter_registry import (
    COMMON_KEYS,
    DEPLOYMENT_ONLY_KEYS,
    SAFETY_BOUNDARY,
    SAFETY_FREE,
    _descriptions_from_lines,
    applied_value,
    applied_value_with,
    classify_safety,
    common_parameters,
    listed_parameters,
    parameter_registry,
    running_value,
    search_parameters,
)
from agent_py_agent.agent.settings.runtime_guard_config import runtime_guard_policy
from agent_py_agent.agent.settings.user_config_capability import (
    BOUNDARY_KEYS,
    is_credential_key,
    mask_value,
)
from agent_py_agent.agent.tooling.user_config_tool import UserConfigTool, _full_config_receipt
from agent_py_agent.agent.user_space.home_layout import home_paths

_BASELINE = Path(__file__).parent / "fixtures" / "parameter_description_baseline.json"
_OPENCODE = {"api_base": "https://opencode.ai/zen/v1", "model_backend": "openai_compatible", "model_reasoning_control": "auto"}


@pytest.mark.parametrize("line,comment", [
    ("a: 1  # 说明", "说明"), ('url: "http://x/#frag"  # 地址', "地址"), ("s: 'it''s # 不是注释'", ""),
    ('q: "# 引号里"', ""), ("n: 3", ""), ("e: 4  #", ""), ("  nested: 5  # 缩进行也能取", "缩进行也能取"),
])
def test_trailing_comment_uses_the_loader_quote_rule(line, comment):
    assert yaml_trailing_comment(line) == comment


def test_descriptions_prefer_the_comment_above_then_the_trailing_comment():
    lines = ["# 上方说明", "a: 1  # 行尾说明", "b: 2  # 行尾说明 b", 'c: "x # 不是注释"  # 真说明', "d: 'y'", "",
             "# 被空行隔开的注释", "", "e: 3", "f: 4  #", "a: 5  # 同名键只取第一次"]
    assert _descriptions_from_lines(lines) == {"a": "上方说明", "b": "行尾说明 b", "c": "真说明", "d": "", "e": "", "f": ""}


def test_file_header_block_is_not_the_first_key_description():
    """以空行结束的首段注释说明整份文件；前端目录生成器用同一规则，两边第一个键的说明一致。"""
    lines = ["# 某某配置文件", "# 说明：整份文件的用途", "", "# 第一个键自己的说明", "first: 1", "second: 2"]
    assert _descriptions_from_lines(lines) == {"first": "第一个键自己的说明", "second": ""}


# LLM: 空说明名单仍双向防烂，决策旧字段必须移除而非保留伪说明。
# 函数用途: 验证中文说明与严格基线一致。
def test_empty_descriptions_only_come_from_the_reasoned_baseline():
    """名单外新增空说明失败；名单里的参数有了说明或已删除也失败，逼着名单只减不增。"""
    groups = json.loads(_BASELINE.read_text(encoding="utf-8"))["groups"]
    assert all(group["reason"].strip() and group["keys"] for group in groups)
    listed = [key for group in groups for key in group["keys"]]
    assert len(listed) == len(set(listed)), "基线名单里有重复的键"
    registry = parameter_registry()
    empty = {key for key, spec in registry.items() if not spec.description}
    added = sorted(empty - set(listed))
    assert not added, f"这些参数没有中文说明，请在随包 agent_config.yaml 该键正上方（或行尾）写一句：{added}"
    stale = sorted(set(listed) - empty)
    assert not stale, f"这些参数已有说明或已不存在，请从 {_BASELINE.name} 删掉：{stale}"
    assert "decision_timeout_seconds" not in registry


def test_common_tier_is_a_closed_list_of_existing_non_boundary_parameters():
    """常用层级是封闭的产品决策名单：键必须存在、不能是安全边界项、不重复；登记表的 common 标记与名单一致。"""
    registry = parameter_registry()
    assert len(COMMON_KEYS) == len(set(COMMON_KEYS))
    missing = [key for key in COMMON_KEYS if key not in registry]
    assert not missing, f"常用名单里的键不存在：{missing}"
    boundary = [key for key in COMMON_KEYS if registry[key].safety != SAFETY_FREE or not registry[key].writable]
    assert not boundary, f"常用参数不能是安全边界项：{boundary}"
    assert {key for key, spec in registry.items() if spec.common} == set(COMMON_KEYS)
    assert [spec.key for spec in common_parameters()] == list(COMMON_KEYS)


def test_common_parameters_all_have_descriptions():
    """常用参数必须都有中文说明，也不能进空说明基线；新加常用参数时先在 agent_config.yaml 写说明（2026-09-27 起过渡名单已清空）。"""
    groups = json.loads(_BASELINE.read_text(encoding="utf-8"))["groups"]
    baseline = {key for group in groups for key in group["keys"]}
    assert not set(COMMON_KEYS) & baseline, "常用参数不能留在空说明基线里：先写说明，再从基线删掉"
    registry = parameter_registry()
    undocumented = sorted(key for key in COMMON_KEYS if not registry[key].description)
    assert not undocumented, f"这些常用参数没有中文说明：{undocumented}"


def test_progress_guidance_parameter_has_one_typed_config_and_real_reader():
    spec = parameter_registry()["assistant_progress_updates_enabled"]
    assert spec.default is True and spec.value_type == "bool"
    assert spec.category == "沟通与展示"
    assert spec.safety == SAFETY_FREE and spec.writable
    assert spec.effect == "immediate"
    assert spec.owner_module == "prompting_parts"
    assert spec.reader == "agent/prompting_parts/builder"
    assert "只控制" in spec.description and "软引导" in spec.description


def test_reasoning_effort_applied_value_says_whether_the_model_supports_it():
    unsupported = SimpleNamespace(model_reasoning_effort="max", **_OPENCODE)
    value, rule = applied_value("model_reasoning_effort", unsupported)
    control = resolved_reasoning_control("auto", _OPENCODE["api_base"], "openai_compatible")
    assert value == describe_reasoning_effect("max", control) and "不改变请求" in value and "思考控制方式" in rule
    deepseek = SimpleNamespace(**{**_OPENCODE, "api_base": "https://api.deepseek.com/v1"}, model_reasoning_effort="max")
    assert applied_value("model_reasoning_effort", deepseek)[0] == "按推理强度档位发送：最高（发送 max）。"
    assert "不额外发送" in applied_value("model_reasoning_effort", SimpleNamespace(model_reasoning_effort="auto"))[0]
    # Responses 协议与发送同一换算：ChatGPT 订阅旧档案没有声明档位时，最高档实际发 high，关闭思考不发字段。
    chatgpt = {"model_backend": "openai_responses", "api_base": "https://chatgpt.com/backend-api/codex", "model_reasoning_control": "auto"}
    assert "实际发送 high" in applied_value("model_reasoning_effort", SimpleNamespace(**chatgpt, model_reasoning_effort="max"))[0]
    assert "不改变请求" in applied_value("model_reasoning_effort", SimpleNamespace(**chatgpt, model_reasoning_effort="off"))[0]
    declared = SimpleNamespace(**chatgpt, model_reasoning_effort="max", model_reasoning_levels=["low", "high", "max"])
    assert applied_value("model_reasoning_effort", declared)[0].endswith("（发送 max）。")


def test_extended_effort_applied_value_names_the_provider_effort():
    for level, levels, sent in [("xhigh", ["high", "xhigh"], "xhigh"), ("ultra", ["high", "max", "ultra"], "ultra"),
                               ("ultra", ["high", "max"], "max"), ("xhigh", [], "high")]:
        config = SimpleNamespace(model_backend="openai_responses", model_reasoning_control="effort", api_base="",
                                 model_reasoning_effort=level, model_reasoning_levels=levels)
        assert f"发送 {sent}" in applied_value("model_reasoning_effort", config)[0]


def test_applied_value_with_uses_the_new_value_without_touching_the_config():
    config = SimpleNamespace(max_tokens=16384, model_context_window_tokens=131072, model_reasoning_effort="auto", **_OPENCODE)
    assert applied_value_with("max_tokens", "65536", config)[0] == 32768 and config.max_tokens == 16384
    assert "不改变请求" in applied_value_with("model_reasoning_effort", "max", config)[0]
    assert config.model_reasoning_effort == "auto"
    assert applied_value_with("request_timeout", "300", config) is None
    assert applied_value_with("max_tokens", "很多", config) is None and applied_value_with("max_tokens", "1", None) is None


def test_applied_value_uses_the_single_output_cap_formula():
    """64K 在 128K 窗口模型上实际是 32768；窗口没填（空或 0）按 128000 兜底；没有派生规则的参数不给实际效果。"""
    value, rule = applied_value("max_tokens", SimpleNamespace(max_tokens=65536, model_context_window_tokens=131072))
    assert value == 32768 and "窗口" in rule
    assert applied_value("max_tokens", SimpleNamespace(max_tokens=65536, model_context_window_tokens=0))[0] == 32000
    assert applied_value("max_tokens", SimpleNamespace(max_tokens=65536, model_context_window_tokens=None))[0] == 32000
    assert applied_value("request_timeout", SimpleNamespace(request_timeout=300)) is None
    assert applied_value("max_tokens", None) is None


def test_registry_covers_every_config_field_with_yaml_descriptions():
    registry = parameter_registry()
    # P17：登记表覆盖三份配置；主配置部分仍必须与 AgentConfig 字段一一对应（capability 31 / runtime_guard 23
    # 由各自来源测试锁定），防止登记表悄悄丢字段。
    assert {key for key, spec in registry.items() if spec.source == "agent"} == {item.name for item in fields(AgentConfig) if not item.metadata.get("host_only")}
    assert "64K" in registry["max_tokens"].description
    assert registry["max_tokens"].value_type == "int" and registry["enable_self_learning"].value_type == "bool"
    fuse = registry["goal_continuation_idle_limit"]
    assert fuse.default == 3 and fuse.value_type == "int" and fuse.writable
    assert "0 = 不限" in fuse.description


# LLM: capability按现存字段、守卫按 typed 部署默认登记，决策列表不再是普通配置。
# 函数用途: 验证额外来源的精确字段、类型与说明。
def test_extra_sources_are_registered_with_yaml_descriptions():
    """P17：capability（dataclass 默认值）、runtime_guard 两份配置全部进登记表并带说明。"""
    from agent_py_agent.agent.capability.config import CapabilityConfig

    registry = parameter_registry()
    capability_keys = {item.name for item in fields(CapabilityConfig)} - {"config_warnings"}
    assert {key for key, spec in registry.items() if spec.source == "capability"} == capability_keys
    assert {key for key, spec in registry.items() if spec.source == "runtime_guard"} == {
        "repeat_fail_threshold", "readonly_no_progress_threshold", "repeated_success_hint_threshold",
        "terminal_block_enabled", "repeated_failure_halt_threshold", "hard_failure_halt_enabled",
        "hard_failure_halt_threshold", "tool_rate_window_seconds", "tool_rate_max_calls",
        "tool_circuit_failure_threshold", "tool_circuit_backoff_seconds", "tool_rate_max_records",
        "unknown_command_allowlist", "unknown_command_window_seconds", "unknown_command_max_calls",
        "background_max_tool_rounds", "background_max_tool_calls_per_round",
        "provider_transient_auto_resume_delays_seconds", "provider_transient_auto_resume_total_budget_seconds",
        "provider_supply_backoff_base_seconds",
        "provider_supply_backoff_max_seconds", "provider_transient_redispatch_limit",
    }
    # 默认值/类型与 dataclass 或 YAML 一致；说明全部非空（新键不允许进空说明基线）。
    assert registry["capability_candidate_limit"].default == CapabilityConfig().capability_candidate_limit == 5
    assert registry["capability_candidate_limit"].value_type == "int"
    assert "decision_subagent_model_candidate_profile_ids" not in registry
    assert registry["repeat_fail_threshold"].default == 10 and registry["repeat_fail_threshold"].value_type == "int"
    assert registry["tool_circuit_backoff_seconds"].default == (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)
    assert all(spec.description for key, spec in registry.items() if spec.source != "agent")


def test_switch_effects_match_live_and_restart_bound_consumers():
    registry = parameter_registry()
    for key in ("im_progress_cards_enabled", "im_topic_aggregation_enabled",
                "command_approval_filter_enabled", "target_scope_policy_enabled", "terminal_block_enabled",
                "gateway_receipt_monthly_partitions", "owner_epoch_fence_enabled"):
        assert registry[key].effect == "immediate", key
    for key in ("shell_sandbox_hide_user_home", "plugin_process_sandbox"):
        assert registry[key].effect == "restart_gateway", key
        assert registry[key].tier == "deployment"
        assert not registry[key].writable and not registry[key].user_editable


# LLM: 模型连接字段退出目录；宿主拓扑仍登记但拒写，不能按任意缺失键跳过边界断言。
# 函数用途: 验证所有安全字段拒绝模型写入。
@pytest.mark.parametrize("key", [
    *sorted(BOUNDARY_KEYS), "api_base", "model_backend", "system_prompt", "prompt_files",
    "audit_enabled", "enable_tools", "enable_gateway_restart_tool", "additional_write_roots", "mcp_servers",
    "execution_mode", "computer_use_enabled", "computer_use_observation_enabled", "config_sources",
    "self_dev_worktree", "protect_running_runtime",
])
def test_security_relevant_keys_are_never_model_writable(key):
    registry = parameter_registry()
    if key in {"api_key", "api_key_env", "api_base", "model_backend"}:
        assert key not in registry
    else:
        spec = registry[key]
        assert spec.safety == SAFETY_BOUNDARY and spec.writable is False


# LLM: 普通压缩只使用新键，模型可写性不复活旧别名。
# 函数用途: 验证普通参数仍可经模型入口修改。
@pytest.mark.parametrize("key", ["max_tokens", "request_timeout", "memory_compact_trigger_percent",
                                 "enable_self_learning", "tool_read_max_chars", "agent_name"])
def test_ordinary_parameters_are_model_writable(key):
    assert parameter_registry()[key].writable is True


# LLM: 凭据归部署或模型专用域，旧调优白名单不能恢复普通模型写权。
# 函数用途: 验证登记凭据全部脱敏且不可由模型改。
def test_secret_like_keys_are_writable_only_when_explicitly_listed_and_always_masked():
    for spec in parameter_registry().values():
        if spec.masked:
            assert not spec.writable, spec.key
    secret = parameter_registry()["feishu_app_secret"]
    assert secret.masked and not secret.writable and secret.tier == "deployment"


def test_search_prefers_key_matches_then_descriptions():
    keys = [spec.key for spec in search_parameters("max_tokens", limit=5)]
    assert keys[0] == "max_tokens"
    assert any(spec.key == "max_tokens" for spec in search_parameters("64K"))


def test_applied_value_with_hands_the_rule_the_loaded_type(monkeypatch):
    """回执里的新值是文本；派生规则拿到的必须是重启后加载出来的类型（整数就是 int），不能靠规则自己容忍字符串。"""
    from agent_py_agent.agent.settings import parameter_registry as registry

    monkeypatch.setitem(registry._APPLIED_RULES, "max_tokens", (lambda config: type(config.max_tokens).__name__, "类型"))
    assert applied_value_with("max_tokens", "65536", SimpleNamespace(max_tokens=1)) == ("int", "类型")


# 名字里带 token/prompt/path/owner/home/audit/command，但只是数量、上限、间隔或超时的参数（2026-09-27 前被误判为边界）
_NUMERIC_KNOBS = [
    "home_lesson_stale_caveat_days",
    "background_owner_workers", "background_threads_per_owner",
    "owner_agent_idle_seconds", "owner_agent_pool_max_agents",
    "owner_maintenance_scan_interval_seconds",
]
_CREDENTIALS = ["api_key", "gateway_auth_token", "feishu_app_secret", "feishu_notify_app_secret",
                "feishu_verification_token", "feishu_encrypt_key", "qq_app_secret"]


# LLM: 数字参数不误判凭据，但宿主部署容量仍只读，只有明确用户项可调。
# 函数用途: 验证数字参数的展示与部署写权限分离。
@pytest.mark.parametrize("key", _NUMERIC_KNOBS)
def test_numeric_knobs_with_pointer_like_names_are_free_and_shown_in_full(key):
    spec = parameter_registry()[key]
    assert spec.value_type in {"int", "float"} and spec.safety != SAFETY_BOUNDARY and not spec.masked
    assert spec.writable is (key == "home_lesson_stale_caveat_days")
    assert spec.tier == ("advanced" if key == "home_lesson_stale_caveat_days" else "deployment")
    assert mask_value(key, 1600) == "1600"


# LLM: 模型api_key离开目录，余下登记凭据集合仍须精确，不误伤普通字段。
# 函数用途: 验证登记凭据的完整集合。
def test_new_credential_spellings_hit_no_registered_parameter():
    # is_credential_key 同时决定边界分类：补写法与开关键例外后核对，登记表里脱敏的仍只有这些真凭据，没有误伤普通参数
    assert {key for key, spec in parameter_registry().items() if spec.masked} == set(_CREDENTIALS) - {"api_key"}


# LLM: 迁出的模型凭据仍须验证脱敏，现存凭据继续守权限边界。
# 函数用途: 验证历史和现行凭据的脱敏与归属。
@pytest.mark.parametrize("key", _CREDENTIALS)
def test_real_credentials_stay_masked_boundary_everywhere(key):
    registry = parameter_registry()
    if key == "api_key":
        assert key not in registry
    else:
        assert registry[key].masked and registry[key].safety == SAFETY_BOUNDARY
    assert is_credential_key(key)
    assert mask_value(key, "FAKE-1234567890") == "FAK***"  # 原来 api_key、gateway_auth_token 等在回显里是明文


def test_credential_names_match_whole_trailing_segments_only():
    assert all(is_credential_key(key) for key in ("token", "new_service_api_key", "bot_token", "smtp_password", "x_cookies"))
    assert not any(is_credential_key(key) for key in ("max_tokens", "input_media_token_reserve", "token_budget",
                                                      "model_context_window_tokens", "keyboard_shortcuts", "api_keys_count"))
    # 2026-09-27 补的常见写法，同样只认完整末尾片段
    assert all(is_credential_key(key) for key in ("db_pass", "ftp_passwd", "mysql_pwd", "ssh_private_key", "aws_secret_key",
                                                  "aws_secret_access_key", "basic_auth", "auth", "pass"))
    assert not any(is_credential_key(key) for key in ("auth_enabled", "access_mode", "path_access_mode", "oauth", "bypass",
                                                      "compass", "model_auth_ref", "aws_access_key_id", "pwd_hint"))
    # 旧迁移开关已退休，不再向参数目录提供可关闭的宿主认证边界。
    assert "gateway_require_local_credential" not in parameter_registry()
    assert is_credential_key("gateway_require_local_credential")
    assert classify_safety("gateway_require_local_credential", "bool") == SAFETY_BOUNDARY
    # 凭据名即使是数字类型也仍是边界（不因“数字不指向任何东西”被放开）
    assert classify_safety("bot_token", "int") == SAFETY_BOUNDARY and classify_safety("bot_token_limit", "int") != SAFETY_BOUNDARY


# LLM: 退役审计期限不得残留，路径、身份和部署凭据均不能由模型写，不复活飞书例外。
# 函数用途: 验证路径与治理参数的不可写边界。
@pytest.mark.parametrize("key", [
    "additional_write_roots", "prompt_files", "system_prompt", "my_agent_home", "self_dev_worktree", "path_dangerous_roots",
    "my_agent_owner_provider", "my_agent_owner_kind", "my_agent_owner_id", "feishu_app_id", "feishu_app_secret",
    "feishu_verification_token", "feishu_encrypt_key", "qq_app_id", "qq_app_secret", "gateway_port",
    "feishu_personal_idle_lock_seconds", "cli_audit_cleanup_days", "mcp_servers",
])
def test_paths_write_scope_channel_credentials_and_owner_identity_stay_boundary(key):
    """收紧只放开数字类旋钮：路径、写入范围、飞书/QQ 凭据、owner 身份、访问锁与审计保留期仍是边界（飞书凭据另有显式放行）。"""
    registry = parameter_registry()
    if key == "cli_audit_cleanup_days":
        assert key not in registry
    else:
        assert registry[key].safety == SAFETY_BOUNDARY and not registry[key].writable



def test_corrected_descriptions_say_what_the_code_does():
    """验证可写根与 prompt 文件的说明归属，以及子代理容量陈旧阈值的用途。"""
    registry = parameter_registry()
    roots = registry["additional_write_roots"].description
    assert "可写根" in roots and "prompt" not in roots
    assert "prompt 文件" in registry["prompt_files"].description
    lease = registry["lease_stale_without_heartbeat_seconds"].description
    assert "子代理容量维护" in lease and "runner 心跳" in lease
    assert "capacity_residual_unsupervised" in lease
    assert "审计来源采集 worker" not in lease and "Gateway" not in lease


# LLM: 所有磁盘事实仅写 pytest 临时目录；显式 revision 用来确认测试没有把内存赋值误作持久修改。
# 函数用途: 保存一份稀疏宿主策略，返回其真实标准路径。
def _save_policy(root, revision, threshold):
    path = root / "config" / "deployment_policy.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema_version": "deployment-policy.v1", "revision": revision,
                                "runtime_guards": {"repeat_fail_threshold": threshold}}), encoding="utf-8")
    return path


# LLM: 宿主根与用户配置位置显式分开，防止测试不经意依赖进程默认 Home；此 helper 只写临时用户文件。
# 函数用途: 构造可供真实工具和聊天展示入口读取的管理员运行上下文。
def _agent(tmp_path):
    root = tmp_path / "host"
    user_path = tmp_path / "desktop.yaml"
    user_path.write_text("agent_name: test\n", encoding="utf-8")
    config = AgentConfig(my_agent_home=str(root), config_path=str(user_path))
    paths = replace(home_paths(root), owner_provider="local", owner_kind="main", owner_id="main")
    return SimpleNamespace(config=config, home_paths=paths, root=tmp_path)


# LLM: 快照来自真实 loader，改盘后不重建；各入口必须继续消费绑定快照而不是磁盘最新 revision。
# 函数用途: 验证参数读口、聊天 show 和模型工具共同保持冻结阈值。
def test_frozen_guard_snapshot_survives_disk_revision_and_environment_change(tmp_path, monkeypatch):
    agent = _agent(tmp_path)
    root = agent.home_paths.root
    _save_policy(root, 1, 7)
    frozen = runtime_guard_policy(trusted_host_paths=agent.home_paths)
    agent.config.runtime_guard_policy = frozen
    _save_policy(root, 2, 13)
    other = tmp_path / "other-host"
    _save_policy(other, 3, 19)
    monkeypatch.setenv("MY_AGENT_HOME", str(other))
    assert load_deployment_policy(trusted_host_paths=agent.home_paths).revision == 2
    assert running_value(parameter_registry()["repeat_fail_threshold"], agent.config) == 7
    shown = _show(agent.config, "repeat_fail_threshold")
    assert "当前运行值：7" in shown and "当前运行值：13" not in shown
    assert "持久部署策略值：13" in shown and "重载" in shown
    result = UserConfigTool(agent).execute({"action": "view", "key": "repeat_fail_threshold"})
    assert result.ok
    payload = json.loads(result.output)
    assert payload["parameter"]["running_value"] == "7"
    assert payload["fact"]["effective"] == "13"


# LLM: 显式传入的已校验策略优先于 config 绑定；非法对象不转为磁盘读取，也不伪装成 typed 默认。
# 函数用途: 验证直接调用方可以传快照且保持类型边界。
def test_running_value_accepts_explicit_frozen_policy(tmp_path):
    config = _agent(tmp_path).config
    config.runtime_guard_policy = RuntimeGuardPolicy(repeat_fail_threshold=7)
    spec = parameter_registry()["repeat_fail_threshold"]
    assert running_value(spec, config, policy=RuntimeGuardPolicy(repeat_fail_threshold=11)) == 11
    assert running_value(spec, policy=RuntimeGuardPolicy(repeat_fail_threshold=0)) == 0
    assert running_value(spec, config, policy=SimpleNamespace(repeat_fail_threshold=17)) == "unknown"


# LLM: 没有冻结实例时即使磁盘合法也只能展示持久值；默认值单独可见，不代表当前进程已经采用它。
# 函数用途: 验证静态配置下 show、搜索、全量列表和工具都不把磁盘阈值称作运行值。
@pytest.mark.parametrize("threshold", [0, 13])
def test_without_snapshot_running_is_unknown_and_persistent_value_is_labelled(tmp_path, threshold):
    agent = _agent(tmp_path)
    _save_policy(agent.home_paths.root, 2, threshold)
    spec = parameter_registry()["repeat_fail_threshold"]
    assert running_value(spec, agent.config) == "unknown"
    assert running_value(spec) == "unknown"
    shown = _show(agent.config, spec.key)
    assert f"持久部署策略值：{threshold}" in shown and "待重载" in shown
    assert "当前运行值：unknown" in shown and "快照" in shown
    assert f"当前运行值：{threshold}" not in shown
    assert "unknown" in _all_line(spec, agent.config, set())
    assert "unknown" in _search(agent.config, spec.key)
    result = UserConfigTool(agent).execute({"action": "view", "key": spec.key})
    assert result.ok
    parameter = json.loads(result.output)["parameter"]
    assert parameter["running_value"] == "unknown"
    assert parameter["running_value_status"] == "unknown"


# LLM: 已冻结的合法快照不因后来的坏盘或文件删除失效；缺快照时则不能吞错声称运行默认。
# 函数用途: 验证策略后续损坏或消失时运行事实仍保持准确。
@pytest.mark.parametrize("disk_state", ["corrupt", "missing"])
def test_frozen_value_remains_known_when_persistent_source_is_unavailable(tmp_path, disk_state):
    agent = _agent(tmp_path)
    path = _save_policy(agent.home_paths.root, 1, 7)
    agent.config.runtime_guard_policy = runtime_guard_policy(trusted_host_paths=agent.home_paths)
    if disk_state == "corrupt":
        path.write_text("{broken", encoding="utf-8")
    else:
        path.unlink()
    assert running_value(parameter_registry()["repeat_fail_threshold"], agent.config) == 7
    assert "当前运行值：7" in _show(agent.config, "repeat_fail_threshold")
    del agent.config.runtime_guard_policy
    assert running_value(parameter_registry()["repeat_fail_threshold"], agent.config) == "unknown"


# LLM: 只读是参数中心的权限边界，不代表宿主无策略覆盖能力；实际工具与聊天必须说明同一权威来源。
# 函数用途: 验证来源文案准确并保持真实写入拒绝及零台账副作用。
def test_guard_source_is_deployment_policy_and_parameter_writer_stays_readonly(tmp_path):
    agent = _agent(tmp_path)
    _save_policy(agent.home_paths.root, 1, 7)
    result = UserConfigTool(agent).execute({"action": "view", "key": "repeat_fail_threshold"})
    assert result.ok
    parameter = json.loads(result.output)["parameter"]
    assert "deployment_policy.json" in parameter["source_readonly"]
    assert "Python 默认" in parameter["source_readonly"]
    assert "随包默认" not in parameter["source_readonly"]
    assert parameter["source_readonly"] in _show(agent.config, "repeat_fail_threshold")
    report = changes.set_parameter("repeat_fail_threshold", "13",
                                   paths=changes.WritePaths(user_path=agent.config.config_path),
                                   origin=changes.ChangeOrigin("test"))
    assert (report["ok"], report["code"]) == (False, "PARAMETER_SOURCE_READ_ONLY")
    assert "部署" in report["error"] and "随包" not in report["error"]
    assert changes.parameter_history(user_path=agent.config.config_path) == []


# LLM: 常用名单是产品显式决策，只校验两个错位键的归属和原有常用总量，不以新增键凑数。
# 函数用途: 验证 HTTP 超时归常用而输出外置阈值归高级。
def test_http_timeout_and_externalization_have_the_correct_tiers():
    registry = parameter_registry()
    assert registry["tool_http_timeout"].tier == "common"
    assert registry["tool_output_externalize_min_chars"].tier == "advanced"
    assert len(COMMON_KEYS) == 14


# LLM: 现存目录包含两项高级池容量及宿主拓扑；只恢复拓扑部署归属，不搬无关键凑精确计数。
# 函数用途: 核证当前目录的精确分层、新池与拓扑边界、部署守卫拆分和父级裁决默认值。
def test_listed_parameter_classification_has_exact_counts():
    from agent_py_agent.agent.capability.config import CapabilityConfig

    registry = listed_parameters()
    assert Counter(spec.tier for spec in registry.values()) == {"common": 14, "advanced": 237, "deployment": 203}
    assert sum(spec.source == "runtime_guard" for spec in registry.values()) == 22
    assert len(DEPLOYMENT_ONLY_KEYS) == 179
    assert registry.keys() >= DEPLOYMENT_ONLY_KEYS
    assert len(registry) == 454
    assert "background_report_settled_sample_entries" not in registry
    for key in (
        "model_retry_after_max_seconds",
        "model_retry_jitter_ratio",
        "provider_in_slot_backoff_max_seconds",
        "provider_transient_turn_resume_delays_seconds",
        "provider_transient_turn_resume_max_count",
        "tool_loop_cumulative_repair_limit",
        "tool_loop_invalid_argument_repair_limit",
        "model_empty_response_repair_count",
        "model_first_event_timeout_max_seconds",
    ):
        spec = registry[key]
        assert spec.tier == "advanced" and spec.writable and spec.user_editable
        assert spec.effect == "restart_gateway" and spec.description
    assert {
        "local_store_shadow_rebuild_backoff_initial_seconds",
        "local_store_shadow_rebuild_backoff_max_seconds",
        "local_store_shadow_rebuild_owner_quiet_seconds",
        "im_ingress_stage_workers",
        "feishu_media_download_timeout_seconds",
        "gateway_terminal_loose_grace_seconds",
    } <= DEPLOYMENT_ONLY_KEYS
    assert "tool_catalog_include_examples" not in parameter_registry()
    overlap = registry["scheduler_interval_overlap_policy"]
    assert (overlap.default, overlap.range, overlap.tier) == ("backlog", "backlog|skip|coalesce", "deployment")
    assert not overlap.writable
    assert registry["cold_segment_period"].range == "day|week"
    assert registry["cold_segment_max_bytes"].default == 50 * 1024 * 1024
    grace = registry["legacy_segment_unlink_grace_days"]
    assert (grace.default, grace.category, grace.effect, grace.writable) == (7, "存储维护", "immediate", False)
    assert registry["owner_maintenance_pin_stall_retry_count"].default == 3
    for key in ("cold_segment_period", "cold_segment_max_bytes", "owner_maintenance_pin_stall_retry_count"):
        assert registry[key].category == "存储维护"
        assert not registry[key].writable
    # #203 新 owner 网络默认模板只由管理员接口维护：部署层、边界、不可写，管理员文档现读即生效。
    for key in ("new_owner_network_template_external", "new_owner_network_template_external_group",
                "new_owner_network_template_local"):
        spec = registry[key]
        assert key in DEPLOYMENT_ONLY_KEYS
        assert (spec.tier, spec.effect, spec.safety) == ("deployment", "immediate", "boundary")
        assert not spec.writable and not spec.user_editable
    # f43a9f865 内网 OAuth 独立回调监听与 feishu_oauth_redirect_uri 同属部署层边界：只读、改后重启 Gateway 生效，说明取自 yaml 注释。
    for key in ("feishu_oauth_redirect_uri", "feishu_oauth_callback_listen"):
        spec = registry[key]
        assert key in DEPLOYMENT_ONLY_KEYS and spec.source == "capability"
        assert (spec.tier, spec.effect, spec.safety, spec.category) == ("deployment", "restart_gateway", "boundary", "IM 通道")
        assert not spec.writable and not spec.user_editable and spec.description
    stream_wall = registry["model_call_max_seconds"]
    assert stream_wall.tier == "advanced" and stream_wall.writable and stream_wall.user_editable
    assert stream_wall.default == AgentConfig().model_call_max_seconds == 900
    for key in ("gateway_exec_stall_seconds", "gateway_exec_stall_cpu_cores"):
        assert key in DEPLOYMENT_ONLY_KEYS
        spec = registry[key]
        assert (spec.tier, spec.effect) == ("deployment", "restart_gateway")
        assert not spec.user_editable and not spec.writable
    for key in ("gateway_restart_mode", "gateway_restart_fast_timeout_seconds"):
        assert registry[key].tier == "deployment" and not registry[key].user_editable
    for key in ("technical_cutoff_continuation_enabled", "tool_wait_input_reply_enabled"):
        assert registry[key].tier == "advanced" and registry[key].effect == "immediate"
    capacity = registry["gateway_llm_inflight_limit"]
    assert capacity.tier == "deployment" and capacity.effect == "restart_gateway" and not capacity.user_editable
    streaming = registry["tui_default_verbose_level"]
    assert streaming.tier == "advanced" and streaming.writable and streaming.user_editable
    pulse = registry["memory_compact_progress_heartbeat_seconds"]
    assert pulse.tier == "advanced" and pulse.writable and pulse.user_editable
    assert pulse.default == AgentConfig().memory_compact_progress_heartbeat_seconds == 5.0
    logs = registry["background_dispatch_log_max_bytes"]
    assert logs.tier == "deployment" and not logs.writable and not logs.user_editable
    assert logs.default == AgentConfig().background_dispatch_log_max_bytes == 4 * 1024 * 1024
    pin = registry["tool_discovery_cache_pin_enabled"]
    assert pin.tier == "advanced" and pin.writable and pin.user_editable
    assert pin.value_type == "bool" and pin.default is True and pin.effect == "immediate"
    for key in ("gateway_http_control_lane_workers", "gateway_native_stream_max"):
        assert registry[key].tier == "advanced" and registry[key].writable and registry[key].user_editable
    assert "gateway_worker_process_count" not in registry
    assert {"max_background_agents", "max_background_agents_per_user", "background_agent_idle_retire_hours"}.isdisjoint(registry)
    parent_review = registry["parent_capability_review_enabled"]
    assert parent_review.default is CapabilityConfig().parent_capability_review_enabled is True
    assert parent_review.tier == "deployment"
    assert not parent_review.writable and not parent_review.user_editable
    assert registry["im_topic_aggregation_enabled"].tier == "advanced"
    assert registry["im_progress_cards_enabled"].tier == "advanced"
    for key in (
        "memory_lesson_archive_days",
        "self_learning_evict_seconds",
        "self_learning_merge_similarity_percent",
        "self_learning_recommended_explore_percent",
        "user_profile_dream_entry_threshold",
        "user_profile_dream_token_threshold",
    ):
        assert registry[key].tier == "advanced"
    assert len(COMMON_KEYS) == len(set(COMMON_KEYS))


@pytest.mark.parametrize("value", [1, 321])
def test_tui_transcript_window_is_discoverable_and_tunable(tmp_path, value):
    """展示上限沿 schema 的数字 writer 查询、保存并回读，无须增加权限白名单或派生公式。"""
    agent = _agent(tmp_path)
    key = "tui_transcript_max_blocks"
    spec = listed_parameters()[key]
    assert spec.tier == "advanced" and spec.writable and spec.user_editable
    assert spec.value_type == "int" and spec.default == 500
    assert spec.unit == "个" and "完整历史" in spec.description
    tool = UserConfigTool(agent)
    found = tool.execute({"action": "search", "key": key})
    assert found.ok and key in found.output
    result = tool.execute({"action": "set", "key": key, "value": str(value)})
    assert result.ok, result.output
    assert load_config(agent.config.config_path).tui_transcript_max_blocks == value
    viewed = tool.execute({"action": "view", "key": key})
    assert viewed.ok
    payload = json.loads(viewed.output)
    assert payload["fact"]["effective"] == str(value)
    # 写盘不冒充已创建 TUI 的热更新；当前运行配置继续保留原值。
    assert payload["parameter"]["running_value"] == "500"
    assert payload["parameter"]["effect_when"] == spec.effect


@pytest.mark.parametrize("value", ["0", "-1", "1.5"])
def test_tui_transcript_window_rejects_invalid_values_without_writing(tmp_path, value):
    """候选须通过正式加载器的最小值和整数约束，拒绝时不留下配置或变更账。"""
    agent = _agent(tmp_path)
    path = Path(agent.config.config_path)
    before = path.read_bytes()
    result = UserConfigTool(agent).execute({"action": "set", "key": "tui_transcript_max_blocks", "value": value})
    assert not result.ok
    assert path.read_bytes() == before
    assert changes.parameter_history(user_path=path) == []


# LLM: 完整回执会重新加载已保存主配置，但守卫必须仍来自原运行快照；无快照不能把重读得到的默认对象冒充运行。
# 函数用途: 验证完整脱敏回执不丢失原冻结守卫，也不借重读磁盘生成假运行值。
def test_full_config_receipt_preserves_original_guard_snapshot(tmp_path):
    agent = _agent(tmp_path)
    _save_policy(agent.home_paths.root, 1, 7)
    agent.config.runtime_guard_policy = runtime_guard_policy(trusted_host_paths=agent.home_paths)
    _save_policy(agent.home_paths.root, 2, 13)
    receipt = _full_config_receipt(agent.config.config_path, None, agent_config=agent.config)
    assert receipt["repeat_fail_threshold"] == "7"
    del agent.config.runtime_guard_policy
    assert _full_config_receipt(agent.config.config_path, None, agent_config=agent.config)["repeat_fail_threshold"] == "unknown"


# LLM: 旧压缩触发键已经退役，属性连读取都不允许；新键缺失只采用正式默认值80。
# 类用途: 捕获旧 fallback 被 eager getattr 意外求值的测试配置。
class _NoLegacyCompactConfig:
    memory_compact_trigger_percent = 85

    # LLM: 仅退役键访问立即失败，其余属性照普通缺失处理，避免测试桩替代真实解析逻辑。
    # 函数用途: 将任何对已删除压缩别名的访问变成可定位的测试失败。
    def __getattr__(self, name):
        if name == "memory_compact_auto_trigger_percent":
            raise AssertionError("不得读取旧压缩触发键")
        raise AttributeError(name)


# LLM: 既覆盖新旧属性同时存在时的 eager fallback，也覆盖只剩旧属性时不能继续采用旧值。
# 函数用途: 验证线程压缩比例不再读取被删除的旧键。
def test_compact_threshold_never_reads_the_deleted_alias():
    result = resolve_thread_compact_policy(SimpleNamespace(config=_NoLegacyCompactConfig()), use_frozen=False)
    assert result["effective_trigger_percent"] == 85
    legacy = SimpleNamespace(memory_compact_auto_trigger_percent=93)
    result = resolve_thread_compact_policy(SimpleNamespace(config=legacy), use_frozen=False)
    assert result["effective_trigger_percent"] == 80


@pytest.mark.parametrize(("raw", "expected", "warns"), [
    ("0", 0.0, False),
    ("0.125", 0.125, False),
    ("86400", 86400.0, False),
    ("-1", 1.0, True),
    ("86401", 1.0, True),
    ("true", 1.0, True),
    (".inf", 1.0, True),
    ("nonsense", 1.0, True),
])
def test_gateway_worker_idle_retire_normalizes_yaml(tmp_path, raw, expected, warns):
    key = "gateway_worker_idle_retire_seconds"
    path = tmp_path / "agent_config.yaml"
    path.write_text(f"{key}: {raw}\n", encoding="utf-8")
    config = load_config(path)
    assert running_value(parameter_registry()[key], config) == expected
    assert type(config.gateway_worker_idle_retire_seconds) is float
    assert any(key in warning for warning in config.config_warnings) is warns
    assert config.config_source_for(key)["source"] == str(path)


@pytest.mark.parametrize("invalid", [True, -1, 86401, float("nan"), float("inf")])
def test_gateway_worker_idle_retire_constructor_rejects_invalid_values(invalid):
    with pytest.raises(ValueError, match="gateway_worker_idle_retire_seconds"):
        AgentConfig(gateway_worker_idle_retire_seconds=invalid)


def test_gateway_stop_late_proof_window_uses_deployment_seconds(tmp_path):
    key = "gateway_stop_late_proof_window_seconds"
    bundled = Path(__file__).parents[1] / "config" / "agent_config.yaml"
    spec = parameter_registry()[key]
    assert running_value(spec, AgentConfig()) == running_value(spec, load_config(bundled)) == spec.default == 600
    assert (spec.source, spec.tier, spec.effect, spec.unit) == ("agent", "deployment", "restart_gateway", "秒")
    assert not spec.writable and not spec.user_editable

    path = tmp_path / "agent_config.yaml"
    for seconds in (0, 37):
        path.write_text(f"{key}: {seconds}\n", encoding="utf-8")
        loaded = load_config(path)
        assert type(running_value(spec, loaded)) is int
        assert running_value(spec, loaded) == seconds
        assert not any(key in warning for warning in loaded.config_warnings)
    for invalid in (-1, True):
        with pytest.raises(ValueError, match=key):
            AgentConfig(**{key: invalid})


@pytest.mark.parametrize("key,default,configured,invalid,unit", [
    ("gateway_inbox_ledger_return_wait_seconds", 0.12, 0.25, 0, "秒"),
    ("gateway_pending_claim_aged_after_seconds", 5.0, 3.5, -1, "秒"),
    ("gateway_pending_claim_aged_lock_timeout_ms", 150, 200, 251, "毫秒"),
    ("tool_artifact_index_lookup_timeout_ms", 500, 750, 0, "毫秒"),
])
def test_hot_path_budgets_have_deployment_authority(tmp_path, key, default, configured, invalid, unit):
    bundled = Path(__file__).parents[1] / "config" / "agent_config.yaml"
    spec = parameter_registry()[key]
    assert running_value(spec, AgentConfig()) == running_value(spec, load_config(bundled)) == spec.default == default
    assert (spec.source, spec.tier, spec.effect, spec.unit) == ("agent", "deployment", "restart_gateway", unit)
    assert spec.description and spec.range and not spec.writable and not spec.user_editable

    path = tmp_path / "agent_config.yaml"
    path.write_text(f"{key}: {configured}\n", encoding="utf-8")
    assert running_value(spec, load_config(path)) == configured
    with pytest.raises(ValueError, match=key):
        AgentConfig(**{key: invalid})


def test_gateway_worker_idle_retire_deployment_authority_and_restart(tmp_path):
    key = "gateway_worker_idle_retire_seconds"
    path = tmp_path / "agent_config.yaml"
    bundled = Path(__file__).parents[1] / "config" / "agent_config.yaml"
    assert load_config(bundled).gateway_worker_idle_retire_seconds == AgentConfig().gateway_worker_idle_retire_seconds == 1.0
    assert load_config(bundled).gateway_event_hub_ring_events == AgentConfig().gateway_event_hub_ring_events == 0
    assert load_config(bundled).gateway_event_fallback_poll_seconds == AgentConfig().gateway_event_fallback_poll_seconds == 0.0
    path.write_text(f"{key}: 15\n", encoding="utf-8")
    started = load_config(path)
    path.write_text(f"{key}: 0\n", encoding="utf-8")
    spec = parameter_registry()[key]
    assert (spec.source, spec.tier, spec.effect, spec.unit) == ("agent", "deployment", "restart_gateway", "秒")
    assert "86400" in spec.range and "0" in spec.description
    assert not spec.writable and not spec.user_editable
    assert "当前运行值：15" in _show(started, key)
    assert "用户配置里：0" in _show(started, key)
    agent = _agent(tmp_path)
    agent.config = started
    result = UserConfigTool(agent).execute({"action": "view", "key": key})
    assert result.ok
    payload = json.loads(result.output)
    view = payload["parameter"]
    assert (view["running_value"], view["writable"], view["effect_when"]) == ("15.0", False, "restart_gateway")
    assert payload["fact"]["user_value"] == "0"
    denied = UserConfigTool(agent).execute({"action": "set", "key": key, "value": "20"})
    assert not denied.ok
    assert (denied.reported_error_code, denied.effect_outcome) == ("PARAMETER_SOURCE_READ_ONLY", "not_started")
    assert changes.parameter_history(user_path=path) == []
    assert running_value(spec, load_config(path)) == 0.0
    for scope in (changes.user_settings_write_scope, changes.cli_deployment_write_scope):
        with scope():
            result = changes.set_parameter(key, "20", paths=changes.WritePaths(user_path=path),
                                           origin=changes.ChangeOrigin("test"))
        assert (result["ok"], result["code"]) == (False, "PARAMETER_SOURCE_READ_ONLY")
        assert path.read_text(encoding="utf-8") == f"{key}: 0\n"
