"""S4-2：配置与鉴权改为不可变快照——热路径无锁无 stat、D-5 时效界、单航班刷新、进程内写同步发布与失败语义。"""
from __future__ import annotations

import copy
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.models import Action
from agent_py_agent.agent.common.cache_freshness import CACHE_TRUST_AGE_SECONDS
from agent_py_agent.agent.settings import live_switches as live
from agent_py_agent.agent.settings import parameter_changes as changes
from agent_py_agent.agent.settings.config import load_config
from agent_py_agent.agent.settings.runtime_guard_config import runtime_guard_policy
from agent_py_agent.agent.settings.user_config_capability import EFFECT_IMMEDIATE

# D-5：带外编辑最迟 1 秒生效；测试按此上限断言，不依赖实现内部的软刷新点。
_BOUND_SECONDS = 1.0


# LLM: 时钟只给 live_switches 的接缝用；真实 mtime 仍由 _write 回拨，保证文件代次可信、签名必变。
# 类用途: 可手动推进的单调时钟。
class _Clock:
    # LLM: 起点任意，只要求单调；不读真实时间。
    # 函数用途: 以固定起点创建时钟。
    def __init__(self) -> None:
        self.now = 1000.0

    # LLM: 被当作 time.monotonic 调用，无副作用。
    # 函数用途: 返回当前假时钟读数。
    def __call__(self) -> float:
        return self.now


# LLM: 只统计调用线程对模块全局锁的获取次数，并原样委托给真实 RLock，不改变互斥语义。
# 类用途: 计数版 _LOCK 替身。
class _CountingLock:
    # LLM: inner 是被替换前的真实锁；只记录 owner 线程的获取。
    # 函数用途: 包装真实锁。
    def __init__(self, inner, owner) -> None:
        self.inner, self.owner, self.acquired = inner, owner, 0

    # LLM: 与 RLock.__enter__ 同语义，先计数再委托。
    # 函数用途: 计数 with 获取。
    def __enter__(self):
        if threading.current_thread() is self.owner:
            self.acquired += 1
        return self.inner.__enter__()

    # LLM: 原样委托释放。
    # 函数用途: 结束 with。
    def __exit__(self, *exc):
        return self.inner.__exit__(*exc)

    # LLM: 与 RLock.acquire 同语义，先计数再委托。
    # 函数用途: 计数显式获取。
    def acquire(self, *args, **kwargs):
        if threading.current_thread() is self.owner:
            self.acquired += 1
        return self.inner.acquire(*args, **kwargs)

    # LLM: 原样委托释放。
    # 函数用途: 显式释放。
    def release(self):
        return self.inner.release()


@pytest.fixture(autouse=True)
def isolated_host(tmp_path, monkeypatch):
    home = tmp_path / "host"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    monkeypatch.setattr(live, "_AUTH_PIPELINE_PRESENT", threading.Event())
    # 显式使用生产时效界，不受其它回归把界钉为 0 的影响。
    monkeypatch.setattr(live, "LIVE_CONFIG_MAX_STALENESS_SECONDS", _BOUND_SECONDS, raising=False)
    return home


@pytest.fixture
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(live, "_monotonic", fake, raising=False)
    return fake


def _write(path, text, *, recent=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)
    if not recent:
        timestamp = time.time() - CACHE_TRUST_AGE_SECONDS - 1
        os.utime(path, (timestamp, timestamp))


def _config(tmp_path, text="enable_tools: true\n"):
    path = tmp_path / "agent.yaml"
    _write(path, text)
    return path, load_config(path)


def _guard_text(terminal, revision=1):
    return json.dumps({"schema_version": "deployment-policy.v1", "revision": revision,
                       "runtime_guards": {"terminal_block_enabled": terminal}})


def _bind_guard(config, home, terminal):
    policy_path = home / "config" / "deployment_policy.json"
    _write(policy_path, _guard_text(terminal))
    config.my_agent_home = str(home)
    config.runtime_guard_policy = runtime_guard_policy(home_root=home)
    return policy_path


def _count_stats(monkeypatch, *, names=()):
    calls = []
    real_stat = os.stat
    caller = threading.current_thread()

    def counted(*args, **kwargs):
        current = threading.current_thread()
        if current is caller or current.name in names:
            calls.append((current.name, os.fspath(args[0])))
        return real_stat(*args, **kwargs)

    monkeypatch.setattr(os, "stat", counted)
    return calls


def test_fresh_snapshot_hot_path_takes_no_global_lock_and_no_stat(tmp_path, isolated_host, clock, monkeypatch):
    path, config = _config(tmp_path, "auth_enabled: true\nenable_tools: true\n")
    _bind_guard(config, isolated_host, False)
    owner = replace(config, enable_tools=False)
    managed = replace(config, config_path="")
    manager = AuthManager(admin_user_id="admin", config=config)
    live.register_live_config(config)
    live.register_live_config(owner)
    live.refresh_live_switches(config)
    # 文件改值后 owner 覆盖挡住新文件值：owner 绑定保持未安定，热路径也必须无锁判断“仍被挡住”。
    _write(path, "auth_enabled: true\nenable_tools: false\n")
    clock.now += 2 * _BOUND_SECONDS
    live.refresh_live_switches(config)
    assert owner._live_switch_binding.settled_revision is None

    counter = _CountingLock(live._LOCK, threading.current_thread())
    monkeypatch.setattr(live, "_LOCK", counter)
    stats = _count_stats(monkeypatch)
    for _ in range(200):
        assert live.refresh_live_switches(config) == frozenset()
        assert live.refresh_live_switches(owner) == frozenset()
        assert live.refresh_live_switches(None) == frozenset()
        assert live.refresh_live_switches(managed) == frozenset()
        _allowed, permission = manager.check("feishu", "alice", Action.READ_TASK, "alice")
        manager.is_admin("alice", "feishu")
        manager.get_role("alice", "feishu")
        manager.authorize(permission, Action.READ_TASK)
    assert counter.acquired == 0, "新鲜快照下热路径不能进入全局锁"
    assert stats == [], "新鲜快照下热路径不能 stat"


@pytest.mark.parametrize("step", [0.05, 1.2])
def test_out_of_band_edit_is_visible_within_bound_and_not_restatted_before(tmp_path, clock, monkeypatch, step):
    path, config = _config(tmp_path, "enable_tools: true\n")
    live.register_live_config(config)
    live.refresh_live_switches(config)
    loads = []
    loader = live.load_config

    def counted_load(*args, **kwargs):
        loads.append(args[0])
        return loader(*args, **kwargs)

    monkeypatch.setattr(live, "load_config", counted_load)
    edited_at = clock.now
    _write(path, "enable_tools: false\n")
    stats = _count_stats(monkeypatch)
    live.refresh_live_switches(config)
    assert stats == [], "时效界内的热路径只读快照，不 stat"
    calls = 0
    while config.enable_tools is not False:
        calls += 1
        clock.now = edited_at + calls * step
        assert calls * step <= _BOUND_SECONDS + step + 1e-9, "带外编辑超过 D-5 时效界仍未生效"
        live.refresh_live_switches(config)
    assert calls * step <= max(_BOUND_SECONDS, step) + 1e-9
    assert len(loads) == 1, f"界内只应重读一次：{len(loads)}"


def test_in_process_write_is_visible_immediately_on_another_and_same_thread(tmp_path, clock, monkeypatch):
    path, config = _config(tmp_path, "memory_hook_enabled: true\n")
    other = replace(config)
    live.register_live_config(config)
    live.register_live_config(other)
    live.refresh_live_switches(config)
    report = changes.set_parameter("memory_hook_enabled", False, paths=changes.WritePaths(path),
                                   origin=changes.ChangeOrigin("model"))
    assert report["ok"], report
    # 时钟未推进：快照仍在时效界内，新值只能来自写入口返回前的同步发布。
    assert config.memory_hook_enabled is False
    assert other.memory_hook_enabled is False
    stats = _count_stats(monkeypatch, names=("s42-reader",))
    seen = {}

    def reader():
        seen["changed"] = live.refresh_live_switches(other)
        seen["value"] = other.memory_hook_enabled

    thread = threading.Thread(target=reader, name="s42-reader")
    thread.start()
    thread.join(10)
    assert seen == {"changed": frozenset(), "value": False}
    assert live.refresh_live_switches(config) == frozenset()
    assert stats == [], f"进程内写入后读者不应再 stat：{stats}"


def test_conversation_status_wait_hot_applies_from_both_write_paths(tmp_path, clock):
    key = "gateway_conversation_status_wait_seconds"
    path, config = _config(tmp_path)
    live.register_live_config(config)
    paths = changes.WritePaths(path)
    origin = changes.ChangeOrigin("model")

    assert config.gateway_conversation_status_wait_seconds == 2.0
    report = changes.set_parameter(key, 6.5, paths=paths, origin=origin)
    assert report["ok"] and report["effect_when"] == EFFECT_IMMEDIATE, report
    assert config.gateway_conversation_status_wait_seconds == 6.5

    saved = path.read_bytes()
    rejected = changes.set_parameter(key, 25.1, paths=paths, origin=origin)
    assert rejected["ok"] is False and rejected["code"] == "PARAMETER_NOT_EFFECTIVE"
    assert path.read_bytes() == saved
    assert len(changes.parameter_history(user_path=path)) == 1

    _write(path, f"{key}: 4.5\n")
    clock.now += _BOUND_SECONDS
    assert live.refresh_live_switches(config) == frozenset({key})
    assert config.gateway_conversation_status_wait_seconds == 4.5

    report = changes.reset_parameter(key, paths=paths, origin=origin)
    assert report["ok"], report
    assert config.gateway_conversation_status_wait_seconds == 2.0


def test_deployment_legacy_segment_grace_can_hot_reload_to_zero(tmp_path, clock):
    key = "legacy_segment_unlink_grace_days"
    path, config = _config(tmp_path)
    live.register_live_config(config)
    assert key in live.LIVE_CONFIG_KEYS
    assert config.legacy_segment_unlink_grace_days == 7

    _write(path, f"{key}: 0\n")
    clock.now += _BOUND_SECONDS
    assert live.refresh_live_switches(config) == frozenset({key})
    assert config.legacy_segment_unlink_grace_days == 0


# LLM: 工作进程池按 create_worker_pool 深拷贝已登记的配置；拷贝不能因来源里的刷新锁、只读快照而失败，来源对象共享不复制，
#   拷贝首次热刷新时登记自己的绑定并读到当前文件值，原配置的绑定不受影响。
# 函数用途: 锁定已登记配置可深拷贝、拷贝与原配置各自跟随热刷新。
def test_bound_config_deep_copies_and_the_copy_binds_itself(tmp_path, clock):
    path, config = _config(tmp_path, "memory_hook_enabled: true\n")
    live.register_live_config(config)
    live.refresh_live_switches(config)
    source = config._live_switch_binding.source
    snapshot = copy.deepcopy(config)
    assert snapshot._live_switch_binding.source is source, "进程级来源共享，不复制"
    assert snapshot._live_switch_binding.config() is config, "拷贝上的绑定仍指向原配置，读取处据此判为未登记"
    report = changes.set_parameter("memory_hook_enabled", False, paths=changes.WritePaths(path),
                                   origin=changes.ChangeOrigin("model"))
    assert report["ok"], report
    assert live.refresh_live_switches(snapshot) == frozenset({"memory_hook_enabled"})
    assert snapshot.memory_hook_enabled is False
    assert snapshot._live_switch_binding.config() is snapshot and snapshot._live_switch_binding.source is source
    live.refresh_live_switches(config)
    assert config.memory_hook_enabled is False and config._live_switch_binding.config() is config


def test_refresh_failure_keeps_last_good_parts_and_fails_closed(tmp_path, isolated_host, clock):
    path, config = _config(tmp_path, "enable_tools: true\n")
    policy_path = _bind_guard(config, isolated_host, False)
    copies = [config, replace(config), replace(config)]
    for candidate in copies:
        live.register_live_config(candidate)
    live.refresh_live_switches(config)
    manager = AuthManager(admin_user_id="admin", config=config)

    # 守卫文件损坏而 YAML 合法变化：YAML 部分对全部副本生效，守卫保留上一版，失败作用域照常报错。
    _write(path, "enable_tools: false\n")
    _write(policy_path, "{invalid")
    clock.now += 2 * _BOUND_SECONDS
    with pytest.raises(ValueError):
        live.refresh_live_switches(config)
    assert [candidate.enable_tools for candidate in copies] == [False, False, False]
    assert all(candidate.runtime_guard_policy.terminal_block_enabled is False for candidate in copies)

    # 主 YAML 解析抛错：保留上一版值；守卫恢复合法后照常生效；认证在失败期间一律拒绝（抛出）。
    _write(policy_path, _guard_text(True, revision=2))
    _write(path, "enable_tools: true\nmodel_retry_backoff_seconds: [-1]\n")
    clock.now += 2 * _BOUND_SECONDS
    with pytest.raises(ValueError):
        live.refresh_live_switches(config)
    assert [candidate.enable_tools for candidate in copies] == [False, False, False]
    assert all(candidate.runtime_guard_policy.terminal_block_enabled is True for candidate in copies)
    for _ in range(3):
        with pytest.raises(ValueError):
            manager.authenticate("chat", "alice")

    # 修复后在时效界内恢复，认证重新可用。
    _write(path, "enable_tools: true\n")
    clock.now += 2 * _BOUND_SECONDS
    assert "enable_tools" in live.refresh_live_switches(config)
    assert [candidate.enable_tools for candidate in copies] == [True, True, True]
    manager.check("feishu", "alice", Action.READ_TASK, "alice")


def test_concurrent_readers_never_observe_mixed_versions_while_writer_flips_two_sources(tmp_path, isolated_host):
    path, config = _config(tmp_path, "enable_tools: true\n")
    policy_path = _bind_guard(config, isolated_host, True)
    live.register_live_config(config)
    live.refresh_live_switches(config)
    stop = threading.Event()
    observed = {True: threading.Event(), False: threading.Event()}
    mixed, errors = [], []

    def reader():
        try:
            while not stop.is_set():
                live.refresh_live_switches(config)
                provenance = config.config_sources
                yaml_value = dict(provenance.applied)["enable_tools"]
                guard_value = dict(provenance.guard_applied)["terminal_block_enabled"]
                signal = observed[yaml_value]
                if not signal.is_set():
                    signal.set()
                if yaml_value is not guard_value:
                    mixed.append((yaml_value, guard_value))
        except Exception as error:  # noqa: BLE001 - 读者异常也是失败证据
            errors.append(repr(error))

    def publish_pair(value, revision):
        # 两个相关来源成对翻转；持刷新锁期间，读取方不会看到半写状态。
        with live.live_config_write_scope((path, policy_path)):
            _write(path, f"enable_tools: {str(value).lower()}\n", recent=True)
            time.sleep(0.002)
            _write(policy_path, _guard_text(value, revision), recent=True)

    readers = [threading.Thread(target=reader, name=f"s42-mixed-{index}") for index in range(8)]
    for thread in readers:
        thread.start()
    try:
        assert observed[True].wait(10), "读者必须观察到初始版本"
        publish_pair(False, 2)
        assert observed[False].wait(10), "读者必须观察到已提交的第二个版本"
        deadline = time.monotonic() + 1.5
        revision = 2
        while time.monotonic() < deadline:
            revision += 1
            publish_pair(revision % 2 != 0, revision)
            time.sleep(0.001)
    finally:
        stop.set()
        for thread in readers:
            thread.join(10)
    assert errors == []
    assert mixed == [], f"读者看到了混合版本：{mixed[:5]}（共 {len(mixed)} 次）"


@pytest.mark.parametrize("age", [0.7, 5.0])
def test_threads_hitting_a_stale_snapshot_cause_exactly_one_refresh(tmp_path, clock, monkeypatch, age):
    path, config = _config(tmp_path)
    copies = [config, *(replace(config) for _ in range(7))]
    for candidate in copies:
        live.register_live_config(candidate)
    live.refresh_live_switches(config)
    clock.now += age
    target = path.resolve()
    yaml_stats = []
    real_stat = os.stat

    def slow_stat(*args, **kwargs):
        if Path(args[0]) == target:
            yaml_stats.append(threading.current_thread().name)
            time.sleep(0.05)
        return real_stat(*args, **kwargs)

    monkeypatch.setattr(os, "stat", slow_stat)
    workers = 16
    barrier = threading.Barrier(workers)

    def hit(index):
        barrier.wait(10)
        return live.refresh_live_switches(copies[index % len(copies)])

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(hit, range(workers)))
    assert results == [frozenset()] * workers
    assert len(yaml_stats) == 1, f"{workers} 个线程撞上过期快照只应刷新一次：{len(yaml_stats)}"
