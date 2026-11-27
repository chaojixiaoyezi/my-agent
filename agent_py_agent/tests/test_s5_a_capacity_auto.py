"""S5-A：§2.2 容量键接受 auto 并按容量画像生效；事件中心在 Gateway 内默认开启（S5-2 / D-2 / D-6）。"""
from __future__ import annotations

import sys

import pytest

from agent_py_agent.agent import owner_scoped_pool
from agent_py_agent.agent.common import capacity_profile as cp
from agent_py_agent.agent.gateway_parts import http_lanes
from agent_py_agent.agent.gateway_parts.request_event_hub import hub_from_config
from agent_py_agent.agent.gateway_parts.request_worker import AdmissionLimits
from agent_py_agent.agent.owner_scoped_pool import OwnerScopedAgentPool
from agent_py_agent.agent.settings.config import AgentConfig, load_config, normalize_agent_config
from agent_py_agent.agent.settings.parameter_changes import ChangeOrigin, WritePaths, set_parameter
from agent_py_agent.agent.settings.parameter_registry import (
    applied_value,
    applied_value_with,
    parameter_registry,
)

GIB = 1024 ** 3
# 今天的默认值（auto 的下限）；无画像时 auto 必须原样取这些值。
TODAY = {
    "gateway_http_max_request_workers": 32, "gateway_http_max_outstanding_requests": 256,
    "gateway_http_listen_backlog": 128, "gateway_http_control_lane_workers": 10,
    "gateway_native_stream_max": 128, "gateway_global_inflight_limit": 500,
    "gateway_user_inflight_limit": 128, "gateway_inbox_global_pending_limit": 128,
    "owner_agent_pool_max_agents": 128, "gateway_event_hub_ring_events": 0,
    "gateway_event_fallback_poll_seconds": 0.0,
    # 60TUI-W1：SQLite 每库连接上限的现值即 sqlite_pool.SQLITE_CONNECTIONS_PER_DB_COUNT。
    "sqlite_connections_per_db": 24,
}
# 总方案 §2.2 表 “Linux 32C/128G” 一列（NOFILE 262144、somaxconn 4096）的派生结果，外加事件中心两项（D-6）。
LINUX_32C = {
    "gateway_http_max_request_workers": 128, "gateway_http_max_outstanding_requests": 2048,
    "gateway_http_listen_backlog": 1024, "gateway_http_control_lane_workers": 16,
    "gateway_native_stream_max": 2048, "gateway_global_inflight_limit": 512,
    "gateway_user_inflight_limit": 128, "gateway_inbox_global_pending_limit": 256,
    "owner_agent_pool_max_agents": 307, "gateway_event_hub_ring_events": 128,
    "gateway_event_fallback_poll_seconds": 2.0,
}


# LLM: 与 initialize_capacity_profile 同形的画像，只换输入；不调 setrlimit、不读宿主。
# 函数用途: 构造一份指定 C/M/F/somaxconn 的容量画像。
def _profile(cpus=32, memory=128 * GIB, nofile=262144, somaxconn=4096):
    return {
        "inputs": {"cpu": {"value": cpus, "source": "test"}, "memory": {"bytes": memory, "source": "test"},
                   "nofile": {"effective": nofile, "usable": nofile, "reason": "test"},
                   "somaxconn": {"value": somaxconn}},
        "reasons": [], "derived": cp.derive_capacity(cpus, memory, nofile, somaxconn=somaxconn), "applied": False,
    }


# LLM: conftest 已让每条用例从无画像开始；这里装一份测试画像，monkeypatch 测完复原。
# 函数用途: 提供安装测试画像的工厂。
@pytest.fixture
def host(monkeypatch):
    def install(**kwargs):
        monkeypatch.setattr(cp, "_PROFILE", _profile(**kwargs))
        return cp._PROFILE

    return install


# LLM: 无画像（CLI、单测）时 auto 取今天的默认值，事件中心保持关闭；默认配置缓存不受画像影响。
# 函数用途: 锁住“无画像不改行为”。
def test_auto_without_profile_is_todays_default(host):
    config = AgentConfig()
    assert {key: getattr(config, key) for key in TODAY} == TODAY
    assert all(record == {"requested": "auto", "effective": TODAY[key], "source": "auto", "reason": "no_profile"}
               for key, record in config._capacity_resolution.items())
    assert hub_from_config(config) is None
    host()
    from agent_py_agent.agent.settings.defaults import default_agent_config, default_config_int

    default_agent_config.cache_clear()
    try:
        assert default_config_int("owner_agent_pool_max_agents") == 128
        assert default_agent_config().gateway_event_hub_ring_events == 0
    finally:
        default_agent_config.cache_clear()


# LLM: 有画像时 auto = max(现值, 派生值)，结果与 §2.2 表一致；事件中心两项由同一配置的其它键派生。
# 函数用途: 校验 auto 在 32C/128G 画像上的全部生效值与理由。
def test_auto_with_profile_takes_the_derived_value(host):
    host()
    config = AgentConfig()
    assert {key: getattr(config, key) for key in LINUX_32C} == LINUX_32C
    record = config._capacity_resolution["gateway_http_max_request_workers"]
    assert record == {"requested": "auto", "effective": 128, "source": "auto", "reason": "formula"}
    assert config._capacity_resolution["gateway_global_inflight_limit"]["source"] == "auto"
    loaded = normalize_agent_config({"gateway_native_stream_max": "AUTO ", "gateway_event_hub_ring_events": "auto"})
    assert loaded[0]["gateway_native_stream_max"] == "auto" and not loaded[1]


# LLM: D-5：补查周期同时是 SSE 心跳与 S5-3 完整复核周期，必须 ≤2 s；64C/256G 上公式值超过 2 s 也封顶在 2 s（ceiling）。
# 函数用途: 锁住大画像上的事件中心补查周期不超过 D-5 的复核上限。
def test_large_host_fallback_stays_within_the_d5_recheck_bound(host):
    host(cpus=64, memory=256 * GIB)
    config = AgentConfig()
    assert config.gateway_event_hub_ring_events > 0
    assert config.gateway_event_fallback_poll_seconds == 2.0
    assert config._capacity_resolution["gateway_event_fallback_poll_seconds"]["reason"] == "ceiling"


# LLM: 派生值低于今天的默认值时取现值（下限）；物理上限再向下截断并记理由。
# 函数用途: 校验 auto 的下限与 FD 预算截断。
def test_auto_floor_and_physical_cap(host):
    profile = host()
    profile["derived"]["http_request_workers"] = {"value": 8, "bound": "formula"}
    profile["derived"]["global_inflight"] = {"value": 250, "bound": "fd_budget"}
    config = AgentConfig()
    assert config.gateway_http_max_request_workers == 32
    assert config._capacity_resolution["gateway_http_max_request_workers"]["reason"] == "floor"
    assert config.gateway_global_inflight_limit == 500
    host(nofile=1256)
    tiny = AgentConfig()
    # FD 预算 = 1256 − 256 = 1000：auto 的全局在途仍取下限 500，显式值超过预算才截断。
    assert tiny.gateway_global_inflight_limit == 500
    assert AgentConfig(gateway_global_inflight_limit=5000).gateway_global_inflight_limit == 1000


# LLM: 显式整数永远优先（即使低于派生值）；超过物理上限时按上限截断，requested 保留原请求、reason 写明上限。
# 函数用途: 校验显式值不被 auto 逻辑改写，只被 FD 预算 / somaxconn 截断。
def test_explicit_integer_wins_and_is_truncated_by_physical_cap(host):
    host(nofile=4096, somaxconn=512)
    config = AgentConfig(gateway_http_max_request_workers=40, gateway_native_stream_max=9000,
                         gateway_http_listen_backlog=4096, gateway_user_inflight_limit=7)
    assert config.gateway_http_max_request_workers == 40
    assert config.gateway_user_inflight_limit == 7
    assert config._capacity_resolution["gateway_http_max_request_workers"] == {
        "requested": 40, "effective": 40, "source": "explicit", "reason": "explicit"}
    # FD 预算 = 4096 − 256 = 3840。
    assert config.gateway_native_stream_max == 3840
    assert config._capacity_resolution["gateway_native_stream_max"] == {
        "requested": 9000, "effective": 3840, "source": "explicit", "reason": "fd_budget"}
    assert config.gateway_http_listen_backlog == 512
    assert config._capacity_resolution["gateway_http_listen_backlog"]["reason"] == "somaxconn"
    # 事件中心 ring 跟随显式的每用户上限，再夹到派生下限 64。
    assert config.gateway_event_hub_ring_events == 64
    with pytest.raises(ValueError, match="gateway_http_max_outstanding_requests"):
        AgentConfig(gateway_http_max_request_workers=512, gateway_http_max_outstanding_requests=16)
    # 本画像 FD 预算 3840：auto 的停泊容量 = max(256, min(3840//4, 64×32)) = 960，仍不小于请求线程数。
    assert AgentConfig(gateway_http_max_request_workers=512).gateway_http_max_outstanding_requests == 960


# LLM: 0 是显式值，保持原义：事件中心关闭（补查随之为 0）、独立车道/流池关闭、待领上限不限。
# 函数用途: 校验 0 在有画像时也不被下限或派生值抬高。
def test_zero_keeps_its_meaning(host):
    host()
    config = AgentConfig(gateway_event_hub_ring_events=0, gateway_http_control_lane_workers=0,
                         gateway_native_stream_max=0, gateway_inbox_global_pending_limit=0)
    assert hub_from_config(config) is None
    assert config.gateway_event_fallback_poll_seconds == 0.0
    assert config._capacity_resolution["gateway_event_fallback_poll_seconds"]["reason"] == "hub_off"
    assert (config.gateway_http_control_lane_workers, config.gateway_native_stream_max,
            config.gateway_inbox_global_pending_limit) == (0, 0, 0)
    hub = hub_from_config(AgentConfig())
    assert hub is not None and hub.ring_events == 128 and hub.fallback_poll_seconds == 2.0


# LLM: /status 的 capacity_profile 块逐键给出 requested/effective/source/reason，applied 只在记录后置 True；
#   常数按消费方实际取值记录。HTTP /status 直接嵌入同一函数的返回值。
# 函数用途: 校验 /status 容量块的形状与 applied 标志。
def test_status_shows_requested_effective_and_reason(host):
    from agent_py_agent.agent.gateway_parts import http_handlers

    host(somaxconn=128)
    assert cp.capacity_profile_status()["applied"] is False
    config = AgentConfig(gateway_http_max_request_workers=40)
    keys = cp.record_config_capacity(config)
    assert http_lanes.http_status_lane_workers() == 8
    status = http_handlers.capacity_profile_status()
    assert status["applied"] is True and status["keys"] == keys
    assert status["keys"]["gateway_http_max_request_workers"] == {
        "requested": 40, "effective": 40, "source": "explicit", "reason": "explicit"}
    assert status["keys"]["gateway_native_stream_max"] == {
        "requested": "auto", "effective": 2048, "source": "auto", "reason": "formula"}
    assert status["first_saturated"] == {"key": "gateway_http_listen_backlog", "resource": "somaxconn"}
    assert status["constants"]["http_status_lane_workers"] == {"effective": 8, "floor": 2, "reason": "formula"}


# LLM: 车道、分片、gw-ready、构造槽这些内部常数都取 max(现值, 派生值)；无画像时等于现值。
# 函数用途: 校验内部常数的消费方读取派生值。
def test_internal_constants_follow_the_profile(host, monkeypatch):
    assert (http_lanes.http_status_lane_workers(), http_lanes.http_stop_lane_workers()) == (2, 2)
    assert http_lanes.http_ready_shard_count(128) == 4
    host()
    assert (http_lanes.http_status_lane_workers(), http_lanes.http_stop_lane_workers()) == (8, 8)
    assert http_lanes.http_ready_shard_count(128) == 8
    assert http_lanes.http_ready_shard_count(512) == 8
    monkeypatch.setattr(owner_scoped_pool, "_OWNER_CONSTRUCTION_SLOTS", owner_scoped_pool._OWNER_CONSTRUCTION_SLOTS)
    slots = owner_scoped_pool.apply_owner_construction_slots()
    if getattr(sys, "_is_gil_enabled", lambda: True)():
        assert slots == 1
    else:
        assert slots == 8 and owner_scoped_pool._OWNER_CONSTRUCTION_SLOTS._initial_value == 8


# LLM: 真实启动 HTTP 服务（回环随机端口、echo 模型），读回生效的线程池、积压、停泊容量、流池、车道、分片与事件中心。
# 函数用途: 校验消费方实际使用 auto 的生效值，事件中心默认在场且带派生 ring 与补查周期。
def test_http_service_uses_effective_values(host, tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    host()
    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    agent = SimpleAgent(AgentConfig(model_backend="echo", enable_tools=False, memory_path="memory.jsonl"),
                        tmp_path / "workspace")
    service = GatewayHTTPServer(0, gateway_paths_from_root(agent.home_paths.root / "gateway"),
                                params=GatewayHTTPServerParams(agent=agent))
    try:
        service.start()
        server, lanes = service.server, service.server._lanes
        assert server.request_queue_size == 1024
        assert server._request_executor._max_workers == server.max_request_workers == 128
        assert server.max_outstanding_requests == server._request_slots._initial_value == 2048
        assert server._deferred.capacity == 2048
        assert lanes._control_executor._max_workers == 16
        assert lanes._status_executor._max_workers == lanes._stop_executor._max_workers == 8
        assert len(lanes.shards) == 8
        assert service.business_stream_pool.max_streams == 2048
        hub = service.request_event_hub
        assert hub is not None and hub.ring_events == 128 and hub.fallback_poll_seconds == 2.0
        # 主题预算 = 在途上限 + 3 × owner 池 + 停泊容量（T5A-04）。
        assert hub.topic_capacity == 512 + 3 * 307 + 2048 and hub.subscribers_per_topic == 128
    finally:
        service.stop()


# LLM: 在途准入、owner 池与 gw-ready 探针池读生效值；派发者按回环 echo Agent 构造，不跑请求。
# 函数用途: 校验在途上限、owner 池上限与 gw-ready 线程数。
def test_admission_owner_pool_and_gw_ready_use_effective_values(host, tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths
    from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
    from agent_py_agent.cli import gateway_loops

    host()
    config = AgentConfig()
    limits = AdmissionLimits.from_config(config)
    assert (limits.user_inflight, limits.global_inflight, limits.owner_inflight) == (128, 512, 307)
    assert OwnerScopedAgentPool(config, root=".")._max_agents == 307
    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    agent = SimpleAgent(AgentConfig(model_backend="echo", enable_tools=False, memory_path="memory.jsonl"),
                        tmp_path / "ws")
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    dispatcher = gateway_loops._RequestDispatcher(
        gateway_loops.GatewayRunContext(agent, paths, tmp_path / "config.yaml"), paths)
    try:
        assert dispatcher._ready_executor._max_workers == min(dispatcher._executor._max_workers, 16) == 16
    finally:
        dispatcher._ready_executor.shutdown(wait=False)
        dispatcher._executor.shutdown(wait=False)


# LLM: 参数中心写 auto 走同一事务：YAML 写成 auto，正式加载器回读请求值；登记表默认 auto、类型 int，派生预览按画像。
# 函数用途: 校验 YAML auto 经 set_parameter 与登记表往返。
def test_yaml_auto_round_trips_through_parameter_changes_and_registry(host, tmp_path):
    key = "gateway_native_stream_max"
    config_path = tmp_path / "agent_config.yaml"
    config_path.write_text(f"{key}: 300\n", encoding="utf-8")
    paths = WritePaths(user_path=config_path)
    report = set_parameter(key, "auto", paths=paths, origin=ChangeOrigin("chat"))
    assert report.get("ok") is True, report
    assert f"{key}: auto" in config_path.read_text(encoding="utf-8")
    loaded = load_config(config_path)
    assert loaded._capacity_resolution[key]["requested"] == "auto" and loaded.gateway_native_stream_max == 128
    spec = parameter_registry()[key]
    assert spec.default == "auto" and spec.value_type == "int"
    assert applied_value(key, loaded)[0] == 128
    host()
    assert applied_value_with(key, "auto", loaded)[0] == 2048
    assert applied_value_with(key, "9000", loaded)[0] == 9000
    report = set_parameter(key, 512, paths=paths, origin=ChangeOrigin("chat"))
    assert report.get("ok") is True, report
    assert load_config(config_path)._capacity_resolution[key] == {
        "requested": 512, "effective": 512, "source": "explicit", "reason": "explicit"}
    assert all(parameter_registry()[name].default == "auto" for name in cp.AUTO_CAPACITY_KEYS)
