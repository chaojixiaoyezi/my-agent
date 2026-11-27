"""T4-R5：Batch-4 三方评审的热配置开关修复（T4-12、T4-13、T4-14、T4-17）。

锁定：
- T4-12：热路径只凭代次与来源元数据身份无锁放行；应用线程发布来源元数据之前，并发读者不能判定“已对齐”而提前返回，
  否则调用方随后 replace 出的副本拿到（新值，旧基线），把热开关当局部覆盖冻结。
- T4-13：写入作用域期间才由另一线程首次加载的来源，在写入口返回前按写后字节（回滚时按恢复后的字节）重新发布。
- T4-14：守卫失败按守卫路径分作用域：一个守卫文件坏了只让引用它的绑定失败（热路径与强制刷新都一样），同一主 YAML 的
  其它绑定照常返回自己的结果；修好后两者都无须重启恢复。任一守卫路径的失败出现或恢复都递增撤销代次；无关守卫的失败
  不再阻止守卫缓存退役，主 YAML 失败仍阻止。
- T4-17：写入作用域退出时某个来源的重读抛出 KeyboardInterrupt，也兜底发布、释放每一把刷新锁，并在全部释放后重抛。
- T4-12（同代次）：未安定绑定在同一代次重新应用时，应用线程写入新值之后、基线与来源元数据更新之前，并发读者同样
  不能凭 pending 复核判定“已对齐”而提前返回。
"""
from __future__ import annotations

import gc
import json
import os
import queue
import threading
import time
import weakref
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

import pytest

from agent_py_agent.agent.auth.epoch import auth_epoch
from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.common.cache_freshness import CACHE_TRUST_AGE_SECONDS
from agent_py_agent.agent.settings import live_switches as live
from agent_py_agent.agent.settings import parameter_changes as changes
from agent_py_agent.agent.settings.config import AgentConfig, load_config
from agent_py_agent.agent.settings.runtime_guard_config import runtime_guard_policy

# D-5 生产时效界：本文件的热路径断言按它推进假时钟（conftest 默认把时效界钉为 0）。
_BOUND_SECONDS = 1.0


# LLM: 只给 live_switches 的单调时钟接缝用；真实 mtime 仍由 _write 回拨，文件代次可信、签名必变。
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


# LLM: 只改环境变量与模块级接缝，全部由 monkeypatch 还原；宿主目录在 tmp_path 下，不触碰真实宿主。
# 函数用途: 隔离宿主目录与认证流水线登记，并显式使用生产时效界。
@pytest.fixture(autouse=True)
def isolated_host(tmp_path, monkeypatch):
    home = tmp_path / "host"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    monkeypatch.setattr(live, "_AUTH_PIPELINE_PRESENT", threading.Event())
    monkeypatch.setattr(live, "LIVE_CONFIG_MAX_STALENESS_SECONDS", _BOUND_SECONDS, raising=False)
    return home


# LLM: 用假时钟替换模块接缝，monkeypatch 还原；快照何时过期完全由用例推进时钟决定。
# 函数用途: 提供可手动推进的单调时钟。
@pytest.fixture
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(live, "_monotonic", fake, raising=False)
    return fake


# LLM: 原子替换写入，换 inode 保证 stat 签名变化；默认把 mtime 回拨出可信窗口，recent 时保留刚写入的时间。
# 函数用途: 写入一个测试来源文件。
def _write(path, text, *, recent=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)
    if not recent:
        timestamp = time.time() - CACHE_TRUST_AGE_SECONDS - 1
        os.utime(path, (timestamp, timestamp))


# LLM: 主 YAML 放在给定目录下，经正式加载器加载；不登记。
# 函数用途: 写入主 YAML 并返回路径与加载出的配置。
def _config(folder, text="enable_tools: true\n"):
    path = folder / "agent.yaml"
    _write(path, text)
    return path, load_config(path)


# LLM: 只生成部署策略 JSON 文本，不写文件。
# 函数用途: 构造一份带终端守卫开关的部署策略。
def _guard_text(terminal, revision=1):
    return json.dumps({"schema_version": "deployment-policy.v1", "revision": revision,
                       "runtime_guards": {"terminal_block_enabled": terminal}})


# LLM: 每个 owner 宿主目录各有一份守卫文件；配置改指向该宿主的守卫策略，返回守卫文件路径。
# 函数用途: 给配置绑定一个独立宿主目录下的守卫文件。
def _bind_guard(config, home, terminal):
    policy_path = home / "config" / "deployment_policy.json"
    _write(policy_path, _guard_text(terminal))
    config.my_agent_home = str(home)
    config.runtime_guard_policy = runtime_guard_policy(home_root=home)
    return policy_path


# LLM: 先全部登记、再逐个刷新，各自引用独立守卫文件的配置都活着时守卫进入来源缓存（任一提前释放会在下一次刷新时
#   就被退役）；随后一起释放配置，返回这些缓存键（守卫路径）。
# 函数用途: 制造若干条已无活绑定引用的守卫缓存。
def _cache_dropped_guards(path, *homes):
    children = []
    for home in homes:
        child = load_config(path)
        _bind_guard(child, home, False)
        live.register_live_config(child)
        children.append(child)
    for child in children:
        live.refresh_live_switches(child)
    keys = {Path(item.runtime_guard_policy.source_path) for item in children}
    references = [weakref.ref(item) for item in children]
    del child, children
    gc.collect()
    assert all(reference() is None for reference in references)
    return keys


# LLM: 另一线程完成一次完整登记（首次加载在 _LOCK 之外读文件），本线程 join 等它结束，先后确定；异常带回本线程。
# 函数用途: 在另一线程里登记配置并等待完成。
def _register_in_thread(config):
    errors = []

    # LLM: 线程体只登记，不刷新；异常记下交给调用线程断言。
    # 函数用途: 登记配置并收集异常。
    def target():
        try:
            live.register_live_config(config)
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=target, name="t4-13-first-load")
    thread.start()
    thread.join(10)
    assert not thread.is_alive() and errors == [], errors


# LLM: 只构造内存快照，不读文件；字段按需覆盖。
# 函数用途: 生成供发布点使用的最小快照。
def _snapshot(**overrides):
    base = live._LiveSnapshot(generation=3, version=(), fresh=None, file_sources=(), guards=MappingProxyType({}),
                              covered=frozenset(), untrusted=frozenset(), checked_at=0.0)
    return replace(base, **overrides)


# LLM: 应用线程在 _apply_snapshot 里发布来源元数据之前暂停（此时新值已写入配置、来源元数据仍是旧基线）；读者线程这时
#   调用热路径。修复后读者看到代次未记、转慢路径并在 _LOCK 上排队；旧顺序下它判定已对齐直接返回。探针只记录读者对
#   _LOCK 的进入尝试，不改变互斥语义；全程无 sleep，先后由事件与队列确定。
# 函数用途: 锁定来源元数据发布之前热路径不提前返回，读者与随后的副本都拿到一致的值与基线。
def test_hot_path_never_reports_current_before_the_binding_provenance_is_published(tmp_path, clock, monkeypatch):
    path, config = _config(tmp_path, "enable_tools: true\n")
    live.register_live_config(config)
    live.refresh_live_switches(config)
    _write(path, "enable_tools: false\n")
    clock.now += 2 * _BOUND_SECONDS
    paused, resume, events, errors = threading.Event(), threading.Event(), queue.Queue(), []
    publish, lock = live._publish_provenance, live._LOCK

    # LLM: 只在应用线程第一次发布来源元数据时暂停；其它线程与之后的调用原样委托。
    # 函数用途: 把应用线程停在来源元数据发布之前。
    def paused_publish(candidate, binding):
        if threading.current_thread().name == "t4-12-applier" and not paused.is_set():
            paused.set()
            resume.wait(10)
        return publish(candidate, binding)

    # LLM: 进入时只为读者线程记一条 lock，再原样委托真实 RLock；退出原样委托。
    # 类用途: 记录读者进入 _LOCK 尝试的锁探针。
    class _ReaderProbe:
        # LLM: 与 RLock.__enter__ 同语义，读者线程先记事件。
        # 函数用途: 记录读者的进入尝试后获取真实锁。
        def __enter__(self):
            if threading.current_thread().name == "t4-12-reader":
                events.put("lock")
            return lock.__enter__()

        # LLM: 与 RLock.__exit__ 同语义。
        # 函数用途: 释放真实锁。
        def __exit__(self, *exc):
            return lock.__exit__(*exc)

    observed = {}

    # LLM: 应用线程只做一次普通刷新；异常记下交给主线程断言。
    # 函数用途: 在应用线程里触发慢路径应用新代次。
    def applier():
        try:
            live.refresh_live_switches(config)
        except BaseException as error:
            errors.append(error)

    # LLM: 读者返回后立即读取值与基线并克隆配置，模拟拿到“已对齐”结果后马上 replace 的调用方。
    # 函数用途: 在读者线程调用热路径并记录它看到的状态。
    def reader():
        try:
            observed["changed"] = live.refresh_live_switches(config)
            observed["view"] = (config.enable_tools, dict(config.config_sources.applied)["enable_tools"])
            observed["clone"] = replace(config)
        except BaseException as error:
            errors.append(error)
        events.put("returned")

    monkeypatch.setattr(live, "_publish_provenance", paused_publish)
    monkeypatch.setattr(live, "_LOCK", _ReaderProbe())
    applying = threading.Thread(target=applier, name="t4-12-applier")
    reading = threading.Thread(target=reader, name="t4-12-reader")
    applying.start()
    try:
        assert paused.wait(10), "应用线程没有停在来源元数据发布之前"
        assert config.enable_tools is False and dict(config.config_sources.applied)["enable_tools"] is True
        reading.start()
        first = events.get(timeout=10)
    finally:
        resume.set()
        applying.join(10)
        if reading.ident is not None:
            reading.join(10)
    assert first == "lock", "来源元数据发布之前，热路径不能判定已对齐而提前返回"
    assert errors == [] and not applying.is_alive() and not reading.is_alive()
    assert observed["changed"] == frozenset() and observed["view"] == (False, False)
    clone = observed["clone"]
    live.register_live_config(clone)
    _write(path, "enable_tools: true\n")
    clock.now += 2 * _BOUND_SECONDS
    live.refresh_live_switches(config)
    assert (config.enable_tools, clone.enable_tools) == (True, True), "副本不能把热开关当局部覆盖冻结"


# LLM: 经真实参数事务写入；在事务的落盘调用处注入“另一线程首次登记”（start+join，先后确定）。write：首次加载读到旧字节后
#   才落盘新值；rollback：落盘候选后首次加载读到候选，随即注入失败让事务恢复原字节。冻结时钟让快照一直在时效界内，
#   写入口返回后的值只能来自作用域退出时的同步发布。
# 函数用途: 锁定写入作用域内首次加载的来源在写入口返回前按写后或回滚后的字节发布。
@pytest.mark.parametrize("variant", ["write", "rollback"])
def test_write_scope_republishes_a_source_first_loaded_inside_it(tmp_path, clock, monkeypatch, variant):
    path, config = _config(tmp_path, "memory_hook_enabled: true\n")
    real_write = changes.write_config_bytes_atomic_unlocked
    calls = []

    # LLM: 只在第一次落盘（候选）时注入；恢复原字节等其后的落盘原样委托。
    # 函数用途: 在事务落盘处确定性地插入另一线程的首次登记。
    def injected_write(target, content):
        calls.append(target)
        if len(calls) > 1:
            return real_write(target, content)
        assert path.resolve() not in live._FILES, "首次加载必须发生在写入作用域之内"
        if variant == "write":
            _register_in_thread(config)
            assert config._live_switch_binding.source.snapshot.fresh.memory_hook_enabled is True
            return real_write(target, content)
        real_write(target, content)
        _register_in_thread(config)
        assert config._live_switch_binding.source.snapshot.fresh.memory_hook_enabled is False
        raise OSError("injected failure after the candidate write")

    monkeypatch.setattr(changes, "write_config_bytes_atomic_unlocked", injected_write)
    report = changes.set_parameter("memory_hook_enabled", False, paths=changes.WritePaths(path),
                                   origin=changes.ChangeOrigin("model"))
    assert report["ok"] is (variant == "write"), report
    expected = variant == "rollback"
    source = config._live_switch_binding.source
    assert source.snapshot.fresh.memory_hook_enabled is expected, "写入口返回前必须按退出时的字节重新发布"
    live.refresh_live_switches(config)
    assert config.memory_hook_enabled is expected


# LLM: 同一主 YAML 的两个活绑定分别引用两个 owner 宿主目录下的守卫文件 A、B。A 损坏期间：A 绑定在热路径与强制刷新都
#   重抛、认证拒绝；B 绑定照常应用 YAML 变化、返回自己的变化键，认证可用；只给 path 的刷新仍按任一失败重抛。修好 A 后
#   两个绑定都在时效界内恢复，无须重启。
# 函数用途: 锁定一个守卫文件失败只作用于引用它的绑定。
def test_broken_guard_file_fails_only_the_bindings_that_reference_it(tmp_path, clock):
    path, config_a = _config(tmp_path, "enable_tools: true\n")
    config_b = load_config(path)
    guard_a = _bind_guard(config_a, tmp_path / "owner-a", False)
    _bind_guard(config_b, tmp_path / "owner-b", False)
    manager_a = AuthManager(admin_user_id="admin", config=config_a)
    manager_b = AuthManager(admin_user_id="admin", config=config_b)
    for candidate in (config_a, config_b):
        live.register_live_config(candidate)
        live.refresh_live_switches(candidate)

    _write(guard_a, "{invalid")
    _write(path, "enable_tools: false\n")
    clock.now += 2 * _BOUND_SECONDS
    assert live.refresh_live_switches(config_b) == frozenset({"enable_tools"}), "B 绑定返回自己的结果"
    assert (config_a.enable_tools, config_b.enable_tools) == (False, False), "YAML 部分对两个绑定都生效"
    for _ in range(2):
        with pytest.raises(ValueError):
            live.refresh_live_switches(config_a)
        with pytest.raises(ValueError):
            live.refresh_live_switches(config_a, force=True)
        with pytest.raises(ValueError):
            manager_a.authenticate("chat", "alice")
        assert live.refresh_live_switches(config_b) == frozenset()
        assert live.refresh_live_switches(config_b, force=True) == frozenset()
        manager_b.authenticate("chat", "alice")
    with pytest.raises(ValueError):
        live.refresh_live_switches(path=path)
    assert config_a.runtime_guard_policy.terminal_block_enabled is False, "失败期间保留上一版守卫"

    _write(guard_a, _guard_text(True, revision=2))
    clock.now += 2 * _BOUND_SECONDS
    assert live.refresh_live_switches(config_a) == frozenset({"terminal_block_enabled"})
    assert config_a.runtime_guard_policy.terminal_block_enabled is True
    assert config_b.runtime_guard_policy.terminal_block_enabled is False
    assert live.refresh_live_switches(config_b) == frozenset()
    manager_a.authenticate("chat", "alice")
    manager_b.authenticate("chat", "alice")


# LLM: 守卫缓存退役只看主 YAML 失败：守卫 A 损坏时，已无活绑定引用的守卫 C、D 的缓存在一次完整扫描后退役；主 YAML
#   解析失败的一轮不算完整成功扫描，不退役，恢复后再退役。
# 函数用途: 锁定无关守卫失败不阻止守卫缓存退役，主 YAML 失败仍阻止。
def test_guard_cache_retirement_ignores_unrelated_guard_failures_but_not_yaml_failures(tmp_path, clock):
    path, config_a = _config(tmp_path, "enable_tools: true\n")
    config_b = load_config(path)
    guard_a = _bind_guard(config_a, tmp_path / "owner-a", False)
    _bind_guard(config_b, tmp_path / "owner-b", False)
    for candidate in (config_a, config_b):
        live.register_live_config(candidate)
        live.refresh_live_switches(candidate)
    source = config_a._live_switch_binding.source
    stale = _cache_dropped_guards(path, tmp_path / "owner-c", tmp_path / "owner-d")
    assert stale <= source.policies.keys()

    _write(guard_a, "{invalid")
    clock.now += 2 * _BOUND_SECONDS
    assert live.refresh_live_switches(config_b) == frozenset()
    assert not stale & source.policies.keys(), "无关守卫失败不能阻止已无活绑定的守卫缓存退役"

    _write(guard_a, _guard_text(False, revision=2))
    stale = _cache_dropped_guards(path, tmp_path / "owner-e")
    _write(path, "enable_tools: true\nmodel_retry_backoff_seconds: [-1]\n")
    clock.now += 2 * _BOUND_SECONDS
    with pytest.raises(ValueError):
        live.refresh_live_switches(config_b)
    assert stale <= source.policies.keys(), "主 YAML 失败的一轮不退役守卫缓存"
    _write(path, "enable_tools: true\n")
    clock.now += 2 * _BOUND_SECONDS
    live.refresh_live_switches(config_b)
    assert not stale & source.policies.keys()


# LLM: 只用内存快照调用发布点，不读文件。守卫失败按路径分作用域：失败路径集合或主 YAML 失败状态变化即递增，同一作用域
#   换一个失败对象不递增；守卫 B 失败时叠加主 YAML 失败，其余绑定新被拒绝，也必须递增。
# 函数用途: 锁定撤销代次在任一作用域的失败出现或恢复时递增。
def test_publish_bumps_the_epoch_when_any_failure_scope_flips(tmp_path):
    guard_a = tmp_path / "owner-a" / "config" / "deployment_policy.json"
    guard_b = tmp_path / "owner-b" / "config" / "deployment_policy.json"
    source = live._FileConfigs(path=tmp_path / "agent.yaml", snapshot=_snapshot())
    steps = [
        ({guard_a: ValueError("a")}, None, 1, "守卫 A 失败出现"),
        ({guard_a: ValueError("a again")}, None, 0, "A 仍失败，不重复递增"),
        ({guard_b: ValueError("b")}, None, 1, "A 恢复、B 失败：B 的绑定新被拒绝"),
        ({guard_b: ValueError("b")}, OSError("yaml"), 1, "叠加主 YAML 失败：其余绑定新被拒绝"),
        ({guard_b: ValueError("b")}, OSError("yaml again"), 0, "作用域不变，不重复递增"),
        ({}, None, 1, "全部恢复"),
    ]
    for failures, yaml_failure, bumps, message in steps:
        before = auth_epoch()
        live._publish(source, _snapshot(guard_failures=MappingProxyType(failures), yaml_failure=yaml_failure))
        assert auth_epoch() - before == bumps, message


# LLM: 两个主 YAML 来源都在写入作用域入口被持有；退出重读第一个时注入 KeyboardInterrupt（只在作用域退出后生效）。
#   两把刷新锁都必须能从另一线程非阻塞取得（RLock 可重入，同线程取得不能证明已释放）；第一个来源兜底发布为立即过期，
#   第二个仍按写后字节发布，KeyboardInterrupt 在全部锁释放后传出。
# 函数用途: 锁定写入作用域退出被非 Exception 打断时不泄漏刷新锁。
def test_write_scope_releases_every_refresh_lock_when_a_republish_is_interrupted(tmp_path, monkeypatch):
    first_path, first = _config(tmp_path / "a", "enable_tools: true\n")
    second_path, second = _config(tmp_path / "b", "enable_tools: true\n")
    for candidate in (first, second):
        live.register_live_config(candidate)
    sources = [first._live_switch_binding.source, second._live_switch_binding.source]
    assert str(sources[0].path) < str(sources[1].path), "入口按路径排序，第一个被重读的是 a"
    armed = threading.Event()
    read_sources = live._read_sources

    # LLM: 作用域退出（armed）后对第一个来源的重读抛出 KeyboardInterrupt，其余原样委托。
    # 函数用途: 模拟重读第一个来源时被 Ctrl-C 打断。
    def interrupted(path, *args, **kwargs):
        if armed.is_set() and path == sources[0].path:
            raise KeyboardInterrupt
        return read_sources(path, *args, **kwargs)

    monkeypatch.setattr(live, "_read_sources", interrupted)
    with pytest.raises(KeyboardInterrupt), live.live_config_write_scope((first_path, second_path)):
        _write(first_path, "enable_tools: false\n", recent=True)
        _write(second_path, "enable_tools: false\n", recent=True)
        armed.set()
    free = []

    # LLM: 另一线程非阻塞取锁，取到即释放，不改变锁状态。
    # 函数用途: 从别的线程核对刷新锁已全部释放。
    def probe():
        for source in sources:
            acquired = source.refresh_lock.acquire(blocking=False)
            free.append(acquired)
            if acquired:
                source.refresh_lock.release()

    thread = threading.Thread(target=probe, name="t4-17-probe")
    thread.start()
    thread.join(10)
    assert free == [True, True], "每一把刷新锁都必须释放"
    assert sources[0].snapshot.checked_at == float("-inf"), "被打断的来源兜底发布为立即过期"
    assert sources[1].snapshot.fresh.enable_tools is False, "其余来源照常按写后字节发布"


# LLM: 只在应用线程、装上钩子后写 enable_tools 时暂停：属性已写入、binding.applied 尚未更新；未装钩子时与父类一致。
# 类用途: 能在属性写入之后暂停的配置子类。
class _PausingConfig(AgentConfig):
    # LLM: 先写属性再调用实例字典里的钩子。
    # 函数用途: 写属性并在 enable_tools 上调用钩子。
    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        hook = vars(self).get("probe_hook")
        if hook is not None and name == "enable_tools":
            hook()


# LLM: 冻结时钟、生产时效界。局部覆盖挡住新文件值，绑定在代次 g 未安定（pending）；撤掉覆盖后同一代次重新应用，
#   应用线程在写入新值之后暂停。读者走热路径：修复前它凭 pending 复核把新值当成“仍被覆盖挡住”而提前返回，拿到
#   （新值，旧基线）；修复后它先在 _LOCK 上等应用线程发布来源元数据。
# 函数用途: 锁定同代次重新应用未安定绑定时热路径不提前返回。
def test_reapplying_a_pending_binding_at_the_same_generation_never_returns_early(tmp_path, clock, monkeypatch):
    path = tmp_path / "agent.yaml"
    _write(path, "enable_tools: true\n")
    config = _PausingConfig(config_path=str(path), enable_tools=True)
    live.register_live_config(config)
    live.refresh_live_switches(config, force=True)
    config.enable_tools = False
    _write(path, "enable_tools: false\n")
    live.refresh_live_switches(config, force=True)
    binding = config._live_switch_binding
    assert binding.settled_revision is None and binding.pending == ("enable_tools",)
    assert live.refresh_live_switches(config) == frozenset()
    config.enable_tools = True
    paused, resume, events = threading.Event(), threading.Event(), queue.Queue()

    # LLM: 只在应用线程第一次写属性时暂停。
    # 函数用途: 把应用线程停在写入新值与更新 applied 基线之间。
    def hook():
        if threading.current_thread().name == "t4-12-pending-applier" and not paused.is_set():
            paused.set()
            resume.wait(10)

    lock = live._LOCK

    # LLM: 读者进入 _LOCK 时记一条 lock，再委托真实锁。
    # 类用途: _LOCK 探针。
    class _Probe:
        # LLM: 同 RLock.__enter__。
        # 函数用途: 记录并获取真实锁。
        def __enter__(self):
            if threading.current_thread().name == "t4-12-pending-reader":
                events.put("lock")
            return lock.__enter__()

        # LLM: 同 RLock.__exit__。
        # 函数用途: 释放真实锁。
        def __exit__(self, *exc):
            return lock.__exit__(*exc)

    view = {}

    # LLM: 读者返回后记下值与基线。
    # 函数用途: 读者线程体。
    def reader():
        live.refresh_live_switches(config)
        view["pair"] = (config.enable_tools, dict(config.config_sources.applied)["enable_tools"])
        events.put("returned")

    config.probe_hook = hook
    monkeypatch.setattr(live, "_LOCK", _Probe())
    applier = threading.Thread(target=live.refresh_live_switches, args=(config,), name="t4-12-pending-applier")
    reading = threading.Thread(target=reader, name="t4-12-pending-reader")
    applier.start()
    try:
        assert paused.wait(10)
        reading.start()
        first = events.get(timeout=10)
    finally:
        resume.set()
        applier.join(10)
        if reading.ident is not None:
            reading.join(10)
    assert first == "lock", f"reader returned early with (value, baseline) = {view.get('pair')}"
    assert view["pair"] == (False, False), "读者等到发布之后：撤掉覆盖后文件值生效，值与基线一致"
