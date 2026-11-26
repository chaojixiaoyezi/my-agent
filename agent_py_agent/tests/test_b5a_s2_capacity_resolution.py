"""B5A-S2：容量键解析——FD 预算的联合截断、replace() 保留 auto 来源、参数中心预览与启动一致、省略键按 auto。"""
from __future__ import annotations

import copy
import dataclasses

import pytest

from agent_py_agent.agent.common import capacity_profile as cp
from agent_py_agent.agent.settings.config import AgentConfig, load_config, normalize_agent_config
from agent_py_agent.agent.settings.parameter_registry import applied_value, applied_value_with
from agent_py_agent.tests.test_s5_a_capacity_auto import _profile

_WORKERS = "gateway_http_max_request_workers"
_OUTSTANDING = "gateway_http_max_outstanding_requests"


# LLM: conftest 已让每条用例从无画像开始；这里装一份测试画像，monkeypatch 测完复原。
# 函数用途: 提供安装测试画像的工厂。
@pytest.fixture
def host(monkeypatch):
    def install(**kwargs):
        monkeypatch.setattr(cp, "_PROFILE", _profile(**kwargs))
        return cp._PROFILE

    return install


def test_valid_explicit_http_capacity_starts_when_the_fd_budget_cuts_below_workers(host):
    host(nofile=1256)  # FD 预算 = 1256 − 256 = 1000
    config = AgentConfig(gateway_http_max_request_workers=1024, gateway_http_max_outstanding_requests=4096)
    assert (config.gateway_http_max_request_workers, config.gateway_http_max_outstanding_requests) == (1000, 1000)
    assert config._capacity_resolution[_OUTSTANDING] == {
        "requested": 4096, "effective": 1000, "source": "explicit", "reason": "fd_budget"}
    assert config._capacity_resolution[_WORKERS] == {
        "requested": 1024, "effective": 1000, "source": "explicit", "reason": "fd_budget"}
    # 显式值本身就违反联合约束：FD 预算参与与否都仍报错。
    for outstanding in (900, 1010):
        with pytest.raises(ValueError, match=_OUTSTANDING):
            AgentConfig(gateway_http_max_request_workers=1024, gateway_http_max_outstanding_requests=outstanding)


def test_replace_keeps_auto_provenance_and_first_saturated(host):
    host(somaxconn=64)
    config = AgentConfig()
    backlog = config._capacity_resolution["gateway_http_listen_backlog"]
    assert backlog == {"requested": "auto", "effective": 64, "source": "auto", "reason": "somaxconn"}
    before = copy.deepcopy(config._capacity_resolution)
    replaced = dataclasses.replace(config, access_mode="workspace-write")
    assert replaced._capacity_resolution == before
    assert all(getattr(replaced, key) == getattr(config, key) for key in cp.AUTO_CAPACITY_KEYS)
    cp.record_config_capacity(replaced)
    assert cp.capacity_profile_status()["first_saturated"] == {"key": "gateway_http_listen_backlog",
                                                                "resource": "somaxconn"}
    changed = dataclasses.replace(config, gateway_user_inflight_limit=7)
    assert changed._capacity_resolution["gateway_user_inflight_limit"] == {
        "requested": 7, "effective": 7, "source": "explicit", "reason": "explicit"}


def test_capacity_preview_matches_startup_including_the_workers_lift(host):
    host(nofile=1256)  # auto 停泊容量派生 = max(256, 1000 // 4) = 256，低于显式请求线程数
    loaded = AgentConfig(gateway_http_max_request_workers=512)
    assert loaded.gateway_http_max_outstanding_requests == 512
    assert loaded._capacity_resolution[_OUTSTANDING]["reason"] == "request_workers"
    assert applied_value(_OUTSTANDING, loaded)[0] == 512
    assert applied_value_with(_OUTSTANDING, "auto", loaded)[0] == 512
    assert applied_value_with(_OUTSTANDING, "600", loaded)[0] == 600


def test_omitted_capacity_key_is_auto_for_the_joint_rule(tmp_path):
    _normalized, warnings = normalize_agent_config({_WORKERS: 512})
    assert not [warning for warning in warnings if _OUTSTANDING in warning], warnings
    normalized, warnings = normalize_agent_config({_WORKERS: 512, _OUTSTANDING: 16})
    assert normalized[_OUTSTANDING] == 512 and any(_OUTSTANDING in warning for warning in warnings)
    path = tmp_path / "agent_config.yaml"
    path.write_text(f"{_WORKERS}: 512\n", encoding="utf-8")
    loaded = load_config(path)
    assert not [warning for warning in loaded.config_warnings if _OUTSTANDING in warning]
    assert loaded._capacity_resolution[_OUTSTANDING]["requested"] == "auto"
    assert loaded.gateway_http_max_outstanding_requests == 512
