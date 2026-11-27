"""QH-1：S0–S8 加进全仓静态门的可变参数接口与无单位常数清出（Q-24），分片缓存清空复位超份额标记（Q-27a）。"""
from __future__ import annotations

from agent_py_agent.agent.common import memory_headroom
from agent_py_agent.agent.common.bounded_byte_cache import ShardedByteBudgetCache
from agent_py_agent.tests import test_architecture_guardrails as guardrails
from agent_py_agent.tests import test_constants_catalog as catalog

GIB = 1024 ** 3

# S0–S8 新增、Q-24 清出全仓可变参数门的四个函数（文件, 函数名）。
_S0_S8_VAR_PARAMETER_FUNCTIONS = {
    ("agent_py_agent/agent/observability/health_metrics.py", "start"),
    ("agent_py_agent/agent/concurrency/daemon_executor.py", "submit"),
    ("agent_py_agent/agent/settings/live_switches.py", "live_config_write_scope"),
    ("agent_py_agent/agent/agent_core/runtime_mixin.py", "_resume"),
}


# 函数用途: 全仓可变参数门里不再有 S0–S8 新增的四个函数（两个标准库形状的覆写登记豁免，两个内部 helper 改序列参数）。
def test_q24_s0_s8_var_parameter_functions_leave_the_guardrail():
    offenders = set()
    for kind, exemptions in (("args", guardrails.BUNDLE_VARARG_FUNCTION_EXEMPTIONS),
                             ("kwargs", guardrails.BUNDLE_KWARG_FUNCTION_EXEMPTIONS)):
        for item in guardrails._var_parameter_offenders(parameter_kind=kind, exemptions=exemptions):
            rel, rest = item.split(":", 1)
            offenders.add((rel, rest.split(" ", 1)[1].split("(", 1)[0]))
    assert offenders & _S0_S8_VAR_PARAMETER_FUNCTIONS == set()


# 函数用途: 三个改名常数在常数目录里带单位与说明，旧名不再出现。
def test_q24_renamed_constants_are_catalog_compliant():
    entries = {entry["name"]: entry for entry in catalog.build_catalog(catalog._ROOT)}
    for name, unit in (("MEMORY_HEADROOM_HOLD_PERCENT", "%"), ("MEMORY_HEADROOM_HYSTERESIS_PERCENT", "%"),
                       ("_TREE_ESTIMATED_ROWS", "行")):
        assert entries[name]["unit"] == unit and entries[name]["description"]
    assert {"MEMORY_HEADROOM_HOLD_RATIO", "MEMORY_HEADROOM_HYSTERESIS_RATIO", "_TREE_ROWS_ESTIMATE"} & set(entries) == set()


# 函数用途: 百分比命名之后暂停与放行水位与改名前的比例写法（0.05 / 0.03）逐字节相同。
def test_q24_percent_watermarks_equal_the_former_ratio_values():
    for memory in (1 * GIB, 16 * GIB, 64 * GIB, 128 * GIB, 1024 * GIB):
        gate = memory_headroom.MemoryAdmissionGate(requested=64, memory_bytes=memory, reader=dict)
        hold = max(int(memory * 0.05), memory_headroom.MEMORY_HEADROOM_HOLD_MIN_BYTES)
        release = hold + max(int(memory * 0.03), memory_headroom.MEMORY_HEADROOM_HYSTERESIS_MIN_BYTES)
        hold = min(hold, int(memory * memory_headroom.MEMORY_HEADROOM_HOLD_MAX_PERCENT / 100))
        release = min(release, int(memory * memory_headroom.MEMORY_HEADROOM_RELEASE_MAX_PERCENT / 100))
        with gate._lock:
            assert gate._watermarks_locked(None) == (hold, release)


# 函数用途: 单条超出分片份额后缓存进入超份额状态；清空后复位，之后的常规写入不再走全局淘汰。
def test_q27a_clear_resets_the_over_share_flag(monkeypatch):
    cache = ShardedByteBudgetCache("q27a", shard_count=2, max_entries=8, max_bytes=100, register_health=False)
    assert cache.put("big", "x", 60)
    assert cache._over_share
    cache.clear()
    assert not cache._over_share
    calls = []
    real = cache._evict_global

    # 函数用途: 记下全局淘汰的调用，照常执行。
    def spy(total_max_entries, total_max_bytes):
        calls.append((total_max_entries, total_max_bytes))
        real(total_max_entries, total_max_bytes)

    monkeypatch.setattr(cache, "_evict_global", spy)
    assert cache.put("small", "y", 10)
    assert calls == []
