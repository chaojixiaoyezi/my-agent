# LLM: 参数操作共用事务与权限门，迁走的模型和部署秘密不能借测试夹具恢复写权。
# 模块用途: 验证真实参数工具、写入回读、回滚及秘密展示。
"""参数中心写入口（2026-09-27）：修改、恢复默认、修改记录与回滚，以及 my-agent 的 user_config 工具入口。

锁定：值按字段类型写入（布尔不加引号，避免 "false" 被当成真）；写后用正式 load_config 回读，不一致恢复原文件；
边界项、列表类型、随包默认 YAML 拒绝；每次写入记账，凭据只记脱敏值且不可回滚；回滚按编号前缀、可连续回滚；
工具路径取当前进程实际加载的配置文件（原来只看从未设置的 MY_AGENT_CONFIG，模型因此误报“没有用户级配置”）。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.settings import parameter_changes as changes
from agent_py_agent.agent.settings.config import AgentConfig, load_config
from agent_py_agent.agent.settings.parameter_changes import ChangeOrigin
from agent_py_agent.agent.settings.user_config_capability import (
    packaged_config_path,
    user_config_path,
)
from agent_py_agent.agent.tooling.user_config_tool import UserConfigTool

_ORIGIN = ChangeOrigin("test")
_DEPLOYMENT_BOOLEANS = (
    "admin_channel_identity_enabled", "audit_enabled", "auth_enabled", "daemon_mutate_state",
    "daemon_start_runners", "enable_gateway_memory_diagnostics", "gateway_per_user_owner_scoping",
    "gateway_edge_identity_required", "gateway_receipt_monthly_partitions", "owner_epoch_fence_enabled",
    "plugin_process_sandbox", "protect_running_runtime", "shell_sandbox_hide_user_home",
)

def _user(tmp_path, text: str = "agent_name: \"myagent\"\n"):
    path = tmp_path / "desktop.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _set(path, key, value):
    return changes.set_parameter(key, value, paths=changes.WritePaths(user_path=path), origin=_ORIGIN)


def test_values_are_written_by_type_and_really_take_effect(tmp_path):
    path = _user(tmp_path)
    max_report = _set(path, "max_tokens", "32768")
    assert max_report["ok"] and max_report["effect_when"] == "restart_gateway" and "/restart" in max_report["effect_text"]
    report = _set(path, "enable_self_learning", "关闭")
    assert report["ok"] and report["effect_when"] == "immediate" and "马上生效" in report["effect_text"]
    assert _set(path, "agent_name", "小助手")["ok"]
    text = path.read_text(encoding="utf-8")
    assert "max_tokens: 32768" in text and "enable_self_learning: false" in text and 'agent_name: "小助手"' in text
    config = load_config(path)
    assert (config.max_tokens, config.enable_self_learning, config.agent_name) == (32768, False, "小助手")


# LLM: 已迁走的模型键不再登记；边界、非法值和未知键拒绝后不能改变原文或台账。
# 函数用途: 验证所有参数拒绝路径无文件副作用。
def test_refusals_leave_the_file_untouched(tmp_path):
    path = _user(tmp_path)
    before = path.read_text(encoding="utf-8")
    cases = {("api_base", "http://evil.example/v1"): "PARAMETER_UNKNOWN", ("system_prompt", "x"): "PARAMETER_BOUNDARY",
             ("max_tokens", "abc"): "PARAMETER_INVALID", ("max_tokens", "-5"): "PARAMETER_INVALID",
             ("agent_name", 'a"b'): "PARAMETER_INVALID", ("model_input_modalities", "text"): "PARAMETER_UNKNOWN",
             ("no_such_key", "1"): "PARAMETER_UNKNOWN"}
    for (key, value), code in cases.items():
        report = _set(path, key, value)
        assert (report["ok"], report["code"]) == (False, code), key
    assert path.read_text(encoding="utf-8") == before
    assert changes.parameter_history(user_path=path) == []
    packaged = changes.set_parameter("max_tokens", "1024", paths=changes.WritePaths(user_path=packaged_config_path()), origin=_ORIGIN)
    assert packaged["code"] == "USER_CONFIG_IS_PACKAGED"


def test_a_value_the_loader_would_change_is_rolled_back(tmp_path, monkeypatch):
    path = _user(tmp_path)
    before = path.read_text(encoding="utf-8")
    monkeypatch.setattr(changes, "_effective", lambda _path, _key: 1)
    report = _set(path, "max_tokens", "32768")
    assert (report["ok"], report["code"]) == (False, "PARAMETER_NOT_EFFECTIVE")
    assert path.read_text(encoding="utf-8") == before


def test_reset_history_and_revert_chain(tmp_path):
    path = _user(tmp_path)
    first = _set(path, "max_tokens", "32768")
    second = _set(path, "max_tokens", "16384")
    assert [item["id"] for item in changes.parameter_history(user_path=path)] == [second["change_id"], first["change_id"]]
    undo = changes.revert_change(second["change_id"][:6], paths=changes.WritePaths(user_path=path), origin=_ORIGIN)
    assert undo["ok"] and load_config(path).max_tokens == 32768
    back_to_default = changes.revert_change(first["change_id"], paths=changes.WritePaths(user_path=path), origin=_ORIGIN)
    assert back_to_default["ok"] and "max_tokens:" not in path.read_text(encoding="utf-8")
    assert changes.reset_parameter("max_tokens", paths=changes.WritePaths(user_path=path), origin=_ORIGIN)["code"] == "PARAMETER_NOT_OVERRIDDEN"
    _set(path, "request_timeout", "300")
    reset = changes.reset_parameter("request_timeout", paths=changes.WritePaths(user_path=path), origin=_ORIGIN)
    assert reset["ok"] and load_config(path).request_timeout == AgentConfig().request_timeout
    assert changes.revert_change("abc", paths=changes.WritePaths(user_path=path), origin=_ORIGIN)["code"] == "CHANGE_NOT_FOUND"


# LLM: 部署秘密不能由参数中心修改；旧明文记录必须经展示出口脱敏，且不能借回滚恢复写权。
# 函数用途: 验证秘密展示与部署写入边界。
def test_secret_changes_are_masked_and_cannot_be_reverted(tmp_path):
    path = _user(tmp_path)
    before = path.read_bytes()
    report = _set(path, "feishu_app_secret", "abcdefsecret")
    assert not report["ok"] and "abcdefsecret" not in json.dumps(report, ensure_ascii=False)
    assert path.read_bytes() == before and changes.parameter_history(user_path=path) == []
    changes.ledger_path(path).write_text(json.dumps({"id": "legacy-secret", "key": "feishu_app_secret", "action": "set",
                                                   "value": "abcdefsecret", "previous": "old-secret", "masked": True}) + "\n")
    entry = changes.displayed_change(changes.parameter_history(user_path=path)[0])
    assert entry["masked"] and "abcdefsecret" not in json.dumps(entry, ensure_ascii=False)
    assert changes.revert_change(entry["id"], paths=changes.WritePaths(user_path=path), origin=_ORIGIN)["code"] == "PARAMETER_SOURCE_READ_ONLY"
    assert path.read_bytes() == before


def _main_agent(path):
    home = SimpleNamespace(owner_provider="local", owner_kind="main", owner_id="main")
    return SimpleNamespace(home_paths=home, config=SimpleNamespace(config_path=str(path), max_tokens=65536))


# LLM: 真实工具使用已加载路径，保存和回滚均走统一事务；现存安全边界依然拒绝模型写入。
# 函数用途: 验证参数工具入口、台账、回滚和权限。
def test_tool_uses_the_loaded_config_file_and_exposes_the_parameter_center(tmp_path, monkeypatch):
    monkeypatch.delenv("MY_AGENT_CONFIG", raising=False)
    path = _user(tmp_path)
    agent = _main_agent(path)
    assert user_config_path(agent.config) == path and user_config_path(None) is None
    tool = UserConfigTool(agent)
    view = json.loads(tool.execute({"action": "view", "key": "max_tokens"}).output)
    assert view["user_config_path"] == str(path) and view["parameter"]["writable"] and view["parameter"]["running_value"] == "65536"
    assert "tunable" not in view["fact"]  # 能否修改只看登记表的 writable（旧白名单字段曾让模型误以为改不了）
    assert view["parameter"]["applied_value"] == 32000  # 替身配置没填窗口，按 128000 兜底夹取
    agent.config.model_context_window_tokens = 131072
    narrowed = json.loads(tool.execute({"action": "view", "key": "max_tokens"}).output)["parameter"]
    assert narrowed["running_value"] == "65536" and narrowed["applied_value"] == 32768
    del agent.config.model_context_window_tokens
    found = json.loads(tool.execute({"action": "search", "query": "max_tokens"}).output)["parameters"]
    assert found[0]["key"] == "max_tokens"
    saved = tool.execute({"action": "set", "key": "max_tokens", "value": "32768", "reason": "用户要求"})
    assert saved.ok and json.loads(saved.output)["saved_to"] == str(path)
    history = json.loads(tool.execute({"action": "history"}).output)["changes"]
    assert history[0]["actor"] == "model" and history[0]["reason"] == "用户要求"
    denied = tool.execute({"action": "set", "key": "gateway_bind_host", "value": "http://x"})
    assert not denied.ok and denied.error_code == "TOOL_PERMISSION_DENIED"
    reverted = tool.execute({"action": "revert", "change_id": history[0]["id"]})
    assert reverted.ok and "max_tokens:" not in path.read_text(encoding="utf-8")


def test_set_receipt_tells_the_new_value_effect_on_the_session_model(tmp_path, monkeypatch):
    """推理强度在不支持调节的模型上写入成功但不改变请求：回执当下说清楚；没有派生规则的参数不多给字段。"""
    monkeypatch.delenv("MY_AGENT_CONFIG", raising=False)
    agent = _main_agent(_user(tmp_path))
    agent.config.api_base, agent.config.model_backend = "https://opencode.ai/zen/v1", "openai_compatible"
    tool = UserConfigTool(agent)
    saved = json.loads(tool.execute({"action": "set", "key": "model_reasoning_effort", "value": "max"}).output)
    assert saved["saved"] == "max" and "不改变请求" in saved["applied_value"] and "思考控制方式" in saved["applied_rule"]
    assert "当前会话模型" in saved["applied_basis"]
    agent.config.model_context_window_tokens = 131072
    capped = json.loads(tool.execute({"action": "set", "key": "max_tokens", "value": "65536"}).output)
    assert capped["applied_value"] == 32768
    agent.config.model_context_window_tokens = 262144
    tool.execute({"action": "set", "key": "max_tokens", "value": "16384"})
    restored = json.loads(tool.execute({"action": "reset", "key": "max_tokens"}).output)
    assert restored["saved"] is None and restored["applied_value"] == 65536  # 恢复默认按登记默认值 65536 计算
    plain = json.loads(tool.execute({"action": "set", "key": "request_timeout", "value": "200"}).output)
    assert plain["ok"] and "applied_value" not in plain
    reset = json.loads(tool.execute({"action": "reset", "key": "model_reasoning_effort"}).output)
    assert reset["saved"] is None and "不额外发送推理参数" in reset["applied_value"]  # 回到默认 auto
    change_id = json.loads(tool.execute({"action": "history", "key": "model_reasoning_effort"}).output)["changes"][0]["id"]
    reverted = json.loads(tool.execute({"action": "revert", "change_id": change_id}).output)
    assert reverted["saved"] == "max" and "不改变请求" in reverted["applied_value"]  # 回滚这次恢复默认，回到 max


def test_tool_search_and_view_mark_the_common_parameters(tmp_path, monkeypatch):
    """user_config 的搜索和查看都标出是否常用（参数中心 COMMON_KEYS），方便模型先推荐常用参数。"""
    monkeypatch.delenv("MY_AGENT_CONFIG", raising=False)
    tool = UserConfigTool(_main_agent(_user(tmp_path)))
    found = json.loads(tool.execute({"action": "search", "query": "max_tokens"}).output)["parameters"]
    assert found[0]["key"] == "max_tokens" and found[0]["common"] is True
    advanced = json.loads(tool.execute({"action": "search", "query": "dynamic_timeout_min"}).output)["parameters"]
    assert advanced[0]["key"] == "dynamic_timeout_min" and advanced[0]["common"] is False
    view = json.loads(tool.execute({"action": "view", "key": "request_timeout"}).output)
    assert view["parameter"]["common"] is True


def test_cli_deployment_allowlist_has_one_canonical_definition():
    from agent_py_agent.cli import config_cmd

    expected = frozenset({"feishu_app_id", "feishu_app_secret", "feishu_verification_token",
                          "feishu_encrypt_key", "feishu_callback_port", *_DEPLOYMENT_BOOLEANS})
    assert getattr(changes, "CLI_DEPLOYMENT_WRITABLE_KEYS", None) == expected
    assert config_cmd.CLI_DEPLOYMENT_WRITABLE_KEYS is changes.CLI_DEPLOYMENT_WRITABLE_KEYS


@pytest.mark.parametrize("key", _DEPLOYMENT_BOOLEANS)
def test_deployment_boolean_is_only_written_by_local_cli(tmp_path, capsys, key):
    from agent_py_agent.cli.parser import main

    path = _user(tmp_path, "gateway_per_user_owner_scoping: false\n" if key == "auth_enabled" else "")
    default = getattr(load_config(path), key)
    target = str(not default).lower()
    before = path.read_bytes()
    paths = changes.WritePaths(user_path=path)
    report = changes.set_parameter(key, target, paths=paths, origin=ChangeOrigin("cli"))
    assert report["code"] == "PARAMETER_SOURCE_READ_ONLY"
    with changes.user_settings_write_scope():
        assert _set(path, key, target)["code"] == "PARAMETER_SOURCE_READ_ONLY"
        assert changes.reset_parameter(key, paths=paths, origin=_ORIGIN)["code"] == "PARAMETER_SOURCE_READ_ONLY"
    assert path.read_bytes() == before
    assert not changes.ledger_path(path).exists()

    assert main(["--config", str(path), "config", "set", key, target]) == 0
    assert getattr(load_config(path), key) is not default
    output = capsys.readouterr().out
    if key in {"plugin_process_sandbox", "shell_sandbox_hide_user_home"}:
        assert "重启 Gateway" in output
    [row] = changes.parameter_history(user_path=path)
    with changes.user_settings_write_scope():
        assert changes.revert_change(row["id"], paths=paths, origin=_ORIGIN)["code"] == "PARAMETER_SOURCE_READ_ONLY"
    assert getattr(load_config(path), key) is not default


def test_cli_auth_combination_is_checked_before_write(tmp_path, capsys):
    from agent_py_agent.cli.parser import main

    path = _user(tmp_path, "auth_enabled: true\ngateway_per_user_owner_scoping: true\n")
    before = path.read_bytes()
    assert main(["--config", str(path), "config", "set", "auth_enabled", "false"]) == 1
    assert "AUTH_CONFIGURATION_UNSAFE" in capsys.readouterr().out
    assert path.read_bytes() == before
    assert not changes.ledger_path(path).exists()


def test_cli_auth_disable_refuses_nonloopback_listener_without_changing_config_or_ledger(tmp_path, capsys):
    from agent_py_agent.cli.parser import main

    path = _user(tmp_path, "auth_enabled: true\ngateway_per_user_owner_scoping: false\ngateway_bind_host: 0.0.0.0\n")
    assert main(["--config", str(path), "config", "set", "auth_enabled", "true"]) == 0
    ledger = changes.ledger_path(path)
    before, history_before = path.read_bytes(), ledger.read_bytes()
    capsys.readouterr()

    assert main(["--config", str(path), "config", "set", "auth_enabled", "false"]) == 1
    output = capsys.readouterr().out
    assert "AUTH_CONFIGURATION_UNSAFE" in output
    assert "nonloopback_without_auth" in output
    assert "此次变更未提交，原配置和台账保留" in output
    assert (path.read_bytes(), ledger.read_bytes()) == (before, history_before)
    assert load_config(path).auth_enabled is True


def test_cli_auth_disable_with_http_listener_disabled_is_allowed(tmp_path):
    from agent_py_agent.cli.parser import main

    path = _user(tmp_path, "auth_enabled: true\ngateway_per_user_owner_scoping: false\n"
                           "gateway_bind_host: 0.0.0.0\ngateway_port: 0\n")

    assert main(["--config", str(path), "config", "set", "auth_enabled", "false"]) == 0
    config = load_config(path)
    assert config.gateway_port == 0
    assert config.auth_enabled is False


def test_auth_effect_is_restart_even_after_pipeline_becomes_present(tmp_path, monkeypatch):
    from threading import Event

    from agent_py_agent.agent.settings import live_switches

    monkeypatch.setattr(live_switches, '_AUTH_PIPELINE_PRESENT', Event())
    path = _user(tmp_path, 'auth_enabled: false\ngateway_per_user_owner_scoping: false\n')
    running = load_config(path)
    live_switches.register_live_config(running)
    with changes.cli_deployment_write_scope():
        report = _set(path, 'auth_enabled', True)
    assert report['ok'] and report['written_value_matches']
    assert report['effect_when'] == 'restart_gateway' and '重启 Gateway' in report['effect_text']
    assert changes.parameter_registry()['auth_enabled'].effect == report['effect_when']
    assert load_config(path).auth_enabled is True
    assert running.auth_enabled is False
    live_switches.note_auth_pipeline_present()
    assert 'auth_enabled' not in live_switches.refresh_live_switches(running, force=True)
    assert running.auth_enabled is False


def test_all_config_transactions_apply_live_changes_to_bound_copies(tmp_path):
    from dataclasses import replace

    from agent_py_agent.agent.settings.live_switches import register_live_config

    path = _user(tmp_path)
    paths = changes.WritePaths(user_path=path)
    first = load_config(path)
    second = replace(first)
    register_live_config(first)
    register_live_config(second)
    opened = _set(path, "enable_self_learning", False)
    assert opened["effect_when"] == "immediate"
    assert first.enable_self_learning is second.enable_self_learning is False
    reset = changes.reset_parameter("enable_self_learning", paths=paths, origin=_ORIGIN)
    assert reset["ok"] and first.enable_self_learning is second.enable_self_learning is True
    reverted = changes.revert_change(reset["change_id"], paths=paths, origin=_ORIGIN)
    assert reverted["ok"] and first.enable_self_learning is second.enable_self_learning is False
    batch = changes.set_parameters({"max_tokens": 32768, "enable_self_learning": True}, paths=paths, origin=_ORIGIN)
    assert batch["ok"] and first.enable_self_learning is second.enable_self_learning is True


def test_business_switch_directory_matches_next_request_after_deployment_refresh(tmp_path):
    from agent_py_agent.agent.conversation.business_access import BusinessError
    from agent_py_agent.agent.settings.live_switches import (
        refresh_live_switches,
        register_live_config,
    )
    from agent_py_agent.tests.test_gap_w2_intercept_actions import Harness

    h = Harness(tmp_path / 'host')
    path = _user(tmp_path, 'business_spaces_enabled: true\n')
    h.host.config = load_config(path)
    register_live_config(h.host.config)
    assert h.call('spaces.list')['items'] == []
    assert _set(path, 'business_spaces_enabled', False)['code'] == 'PARAMETER_BOUNDARY'
    assert changes.parameter_registry()['business_spaces_enabled'].effect == 'immediate'
    path.write_text('business_spaces_enabled: false\n', encoding='utf-8')
    assert 'business_spaces_enabled' in refresh_live_switches(h.host.config, force=True)
    with pytest.raises(BusinessError) as raised:
        h.call('spaces.list')
    assert raised.value.code == 'BUSINESS_NOT_ENABLED'
    path.write_text('business_spaces_enabled: true\n', encoding='utf-8')
    assert 'business_spaces_enabled' in refresh_live_switches(h.host.config, force=True)
    assert h.call('spaces.list')['items'] == []


def test_live_refresh_failure_reports_committed_write(tmp_path, monkeypatch):
    path = _user(tmp_path)

    def fail_refresh(**kwargs):
        raise OSError("synthetic error")

    monkeypatch.setattr(changes, "refresh_live_switches", fail_refresh)
    report = _set(path, "enable_self_learning", False)
    assert report["ok"] and report["live_refresh"]["effect_outcome"] == "committed"
    assert report["live_refresh"]["status"] == "unverified"
    assert report["live_refresh"]["cause"] == "OSError"
    assert "synthetic error" not in report["note"]
    assert load_config(path).enable_self_learning is False
    assert len(changes.parameter_history(user_path=path)) == 1


@pytest.mark.parametrize("key,value,code", [
    ("path_access_mode", "full", "PARAMETER_BOUNDARY"),
    ("system_prompt", "synthetic override", "PARAMETER_BOUNDARY"),
    ("enable_plugins", "true", "PARAMETER_BOUNDARY"),
    ("gateway_bind_host", "0.0.0.0", "PARAMETER_SOURCE_READ_ONLY"),
])
def test_cli_scope_cannot_bypass_inner_security_key_boundary(tmp_path, key, value, code):
    path = _user(tmp_path)
    before = path.read_bytes()
    with changes.cli_deployment_write_scope():
        result = _set(path, key, value)
    assert result["ok"] is False
    assert result.get("code") == code
    assert path.read_bytes() == before
    assert not changes.ledger_path(path).exists()


@pytest.mark.parametrize("key,value", [
    ("feishu_app_id", "synthetic-app"),
    ("feishu_app_secret", "synthetic-secret"),
    ("feishu_verification_token", "synthetic-token"),
    ("feishu_encrypt_key", "synthetic-encrypt"),
    ("feishu_callback_port", "9001"),
])
def test_cli_scope_retains_exact_five_key_write_contract(tmp_path, key, value):
    path = _user(tmp_path)
    with changes.cli_deployment_write_scope():
        result = _set(path, key, value)
    assert result["ok"] is True
    expected = int(value) if key == "feishu_callback_port" else value
    assert getattr(load_config(path), key) == expected
    committed = path.read_bytes()
    assert _set(path, key, value)["code"] == "PARAMETER_SOURCE_READ_ONLY"
    assert path.read_bytes() == committed
