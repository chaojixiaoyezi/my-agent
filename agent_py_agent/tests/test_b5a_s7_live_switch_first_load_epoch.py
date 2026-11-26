"""B5A-S7：读完文件、登记晚于写入作用域退出的首次加载，不再在半个时效界内沿用读前的旧值。

- T5A-14：首次加载在 _LOCK 之外读文件，读完到登记之间可能有写入作用域整段结束（作用域只遍历已登记的来源）。
  登记时写入代次已变就把新来源的快照标为立即过期，首次使用即阻塞一致重读，拿到写后（回滚时恢复后）的字节；
  代次未变的首次加载照旧沿用读到的快照，不多读一次。
"""
from __future__ import annotations

import threading

import pytest

from agent_py_agent.agent.settings import live_switches as live
from agent_py_agent.agent.settings import parameter_changes as changes
from agent_py_agent.tests.test_t4_r5_live_switch_review import _BOUND_SECONDS, _Clock, _config

# 首次加载线程名：只有它的首次读会停在“读完、未登记”处。
_LOADER_NAME = "b5a-s7-first-load"
# 跨线程等待的上限（秒）；正常路径都在毫秒级完成。
_WAIT_SECONDS = 10.0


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


# LLM: 冻结时钟：快照一直在半个时效界内，热路径看到的新值只能来自登记时的过期标记触发的重读。
# 函数用途: 提供可手动推进的单调时钟。
@pytest.fixture
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(live, "_monotonic", fake, raising=False)
    return fake


# LLM: 首次登记跑在独立线程；它的首次读完成后停住，直到用例放行才去登记。异常带回调用线程断言。
# 类用途: 可在“读完、未登记”处暂停的首次加载线程。
class _Loader:
    # LLM: 只建线程与事件，不启动。
    # 函数用途: 为给定配置准备一次首次登记。
    def __init__(self, config) -> None:
        self.read_done = threading.Event()
        self.resume = threading.Event()
        self.errors: list[BaseException] = []
        self._thread = threading.Thread(target=self._run, args=(config,), name=_LOADER_NAME)

    # LLM: 线程体只登记，不刷新。
    # 函数用途: 登记配置并收集异常。
    def _run(self, config) -> None:
        try:
            live.register_live_config(config)
        except BaseException as error:
            self.errors.append(error)

    # LLM: 启动后等到首次读完成（线程停在登记之前）才返回，先后确定。
    # 函数用途: 启动首次加载并等它读完文件。
    def start_and_wait_read(self) -> None:
        self._thread.start()
        assert self.read_done.wait(_WAIT_SECONDS), "首次加载没有走到读文件"

    # LLM: 放行登记并等线程结束；登记本身不做 IO。
    # 函数用途: 让首次加载完成登记。
    def finish(self) -> None:
        self.resume.set()
        self._thread.join(_WAIT_SECONDS)
        assert not self._thread.is_alive() and self.errors == [], self.errors


# LLM: 包住真实一致读：只有首次加载线程在读完之后停住等放行，其它线程（写入作用域、热路径）原样委托。
# 函数用途: 把首次加载的一致读接到可暂停的门上。
def _gate_first_read(monkeypatch, loader):
    real_read = live._read_sources

    # LLM: 先完成真实读取，再在登记之前停住；不改返回值。
    # 函数用途: 读取后按线程名决定是否暂停。
    def gated(*args, **options):
        snapshot = real_read(*args, **options)
        if threading.current_thread().name == _LOADER_NAME:
            loader.read_done.set()
            assert loader.resume.wait(_WAIT_SECONDS)
        return snapshot

    monkeypatch.setattr(live, "_read_sources", gated)


# LLM: 经真实参数事务写入，首次加载在不同时刻读文件、在写入作用域整段结束之后（between：退出时重新收集之后、写入
#   返回之前）才登记。before：事务开始前读到旧字节；inside：作用域内、落盘前读到旧字节；rollback：读到落盘的候选，
#   随即注入失败让事务恢复原字节；between：读到旧字节，在退出复查遍历来源之后登记。冻结时钟下快照一直在半个时效界内，
#   首次使用后的值只能来自登记时的过期标记。
# 函数用途: 锁定登记晚于写入作用域退出的首次加载在首次使用时按写后或回滚后的字节发布。
@pytest.mark.parametrize("variant", ["before", "inside", "rollback", "between"])
def test_first_load_registered_after_a_write_scope_is_reread_on_first_use(tmp_path, clock, monkeypatch, variant):
    path, config = _config(tmp_path, "memory_hook_enabled: true\n")
    loader = _Loader(config)
    _gate_first_read(monkeypatch, loader)
    real_write = changes.write_config_bytes_atomic_unlocked
    real_sources = live._write_scope_sources
    writes = []

    # LLM: 只在第一次落盘（候选）时按变体插入首次加载；恢复原字节等其后的落盘原样委托。
    # 函数用途: 在事务落盘处确定性地插入首次加载的读取。
    def injected_write(target, content):
        writes.append(target)
        if len(writes) > 1 or variant not in ("inside", "rollback"):
            return real_write(target, content)
        assert path.resolve() not in live._FILES, "首次加载必须晚于写入作用域入口"
        if variant == "inside":
            loader.start_and_wait_read()
            return real_write(target, content)
        real_write(target, content)
        loader.start_and_wait_read()
        raise OSError("injected failure after the candidate write")

    # LLM: 退出复查（带 held 的调用）遍历完来源之后，between 变体才放行首次加载登记；其余变体原样委托。
    # 函数用途: 在退出复查之后确定性地插入首次加载的登记。
    def observed_sources(targets, *held):
        result = real_sources(targets, *held)
        if held and variant == "between" and not loader.resume.is_set():
            assert result == [], "首次加载登记之前，退出复查看不到它"
            loader.finish()
        return result

    monkeypatch.setattr(changes, "write_config_bytes_atomic_unlocked", injected_write)
    monkeypatch.setattr(live, "_write_scope_sources", observed_sources)
    if variant in ("before", "between"):
        loader.start_and_wait_read()
    report = changes.set_parameter("memory_hook_enabled", False, paths=changes.WritePaths(path),
                                   origin=changes.ChangeOrigin("model"))
    assert report["ok"] is (variant != "rollback"), report
    if variant == "between":
        assert path.resolve() in live._FILES, "between 变体须在写入返回之前已登记"
    else:
        assert path.resolve() not in live._FILES, "登记必须晚于写入作用域退出"
        loader.finish()
    expected = variant == "rollback"
    live.refresh_live_switches(config)
    source = config._live_switch_binding.source
    assert source.snapshot.fresh.memory_hook_enabled is expected, "撤修复：首次使用沿用了读前的旧快照"
    assert config.memory_hook_enabled is expected


# LLM: 没有写入作用域插在读与登记之间时，首次加载读到的快照照常沿用：冻结时钟下登记与首次使用只读一次文件。
# 函数用途: 锁定写入代次未变的首次加载不多一次重读。
def test_first_load_without_a_concurrent_write_reads_once(tmp_path, clock, monkeypatch):
    _path, config = _config(tmp_path, "memory_hook_enabled: true\n")
    real_read = live._read_sources
    reads = []

    # LLM: 计数后原样委托，不改返回值。
    # 函数用途: 统计一致读次数。
    def counted(*args, **options):
        reads.append(args[0])
        return real_read(*args, **options)

    monkeypatch.setattr(live, "_read_sources", counted)
    live.register_live_config(config)
    live.refresh_live_switches(config)
    assert config.memory_hook_enabled is True
    assert len(reads) == 1, "写入代次未变时首次加载的快照应直接沿用"
